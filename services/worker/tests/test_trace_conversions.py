"""Unit tests for zero-polling trace conversion dispatch, workflow, and retention."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import workflow
from test_plugin_run_activities import LAUNCH_CANCELS, LeakedJobs

from ge_api.db.tables import (
    ComputeUsageAttempt,
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceLane,
    TraceSource,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL
from ge_core.adapters.cloud_run_jobs import ExecutionState, ExecutionView
from ge_core.trace_convert import (
    TRACE_CONVERT_ORDER_ENV,
    ConvertedLane,
    TraceConvertOrder,
    TraceConvertResult,
    checkpoint_name,
    result_name,
    result_prefix,
    trace_conversion_workflow_id,
)
from ge_worker.activities import TRACE_CONVERSIONS, WAKE_TABLES
from ge_worker.batch_events import RUN_EVENTS
from ge_worker.metering import trace_conversion_attempt_key
from ge_worker.plugin_runs import Seen
from ge_worker.trace_conversions import TraceConversionActivities
from ge_worker.workflows.dispatcher import PASS_ACTIVITIES
from ge_worker.workflows.trace_conversion import TraceConversionWorkflow

FOLDER_ID = UUID(int=10)
GROUP_ID = UUID(int=20)
LEAD_ID = UUID(int=30)
CHILD_ID = UUID(int=31)
GRAND_ID = UUID(int=32)
MANIFEST_DIGEST = "sha256:" + "a" * 64
NATIVE_1 = "sha256:" + "1" * 64
ATIF_1 = "sha256:" + "2" * 64
NATIVE_2 = "sha256:" + "3" * 64
NATIVE_3 = "sha256:" + "4" * 64
EXECUTION = "projects/p/locations/us/jobs/ge-plugin-run/executions/exec-1"
NOW = datetime(2026, 12, 4, 17, 0, tzinfo=UTC)
_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "api"
    / "migrations"
    / "versions"
    / "20261204_trace_conversion_columns.py"
)


def _sql(statement: Any) -> str:
    """Compile a SQLAlchemy statement into normalized PostgreSQL SQL."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _session_factory(session: AsyncMock) -> Any:
    """Wrap a mock `AsyncSession` in an async context-manager factory."""

    @asynccontextmanager
    async def factory() -> Any:
        """Yield the mocked session."""
        yield session

    return factory


def _group(
    *,
    status: TraceGroupStatus = TraceGroupStatus.UPLOADED,
    deployment: str | None = "dev",
    execution: str | None = None,
    manifest: str | None = MANIFEST_DIGEST,
) -> TraceGroup:
    """Build a `TraceGroup` ORM instance for mocked worker unit tests."""
    return TraceGroup(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label="Sprint run",
        source=TraceSource.CODEX.value,
        status=status,
        failure=None,
        upload_manifest_digest=manifest,
        uploaded_at=NOW,
        byte_count=512,
        lane_count=2,
        deployment=deployment,
        execution=execution,
        look_at=None,
    )


class _FakeNamed:
    """Minimal in-memory `NamedObjectStore` for worker finish tests."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        """Store initial named objects."""
        self.files: dict[str, bytes] = dict(files or {})
        self.deleted: list[str] = []

    async def read(self, name: str) -> bytes:
        """Read *name* or raise `FileNotFoundError`."""
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> Any:
        """Yield sorted object names starting with *prefix*."""
        del after, limit
        for key in sorted(self.files):
            if key.startswith(prefix):
                yield key

    async def delete_prefix(self, prefix: str) -> int:
        """Delete objects matching *prefix* and record cleanup."""
        matched = [key for key in self.files if key.startswith(prefix)]
        for key in matched:
            del self.files[key]
        self.deleted.append(prefix)
        return len(matched)

    async def delete(self, name: str) -> None:
        """Record deletion and remove *name*."""
        self.deleted.append(name)
        self.files.pop(name, None)


def test_dispatcher_wake_table_and_run_events_wiring() -> None:
    """Trace conversion is wired into dispatcher, `WAKE_TABLES`, and `RUN_EVENTS`."""
    assert "dispatch_trace_conversions" in PASS_ACTIVITIES
    assert TRACE_CONVERSIONS in WAKE_TABLES
    assert TRACE_CONVERSIONS.model is TraceGroup
    assert TRACE_CONVERSIONS.workflow_id(GROUP_ID) == trace_conversion_workflow_id(
        GROUP_ID
    )
    assert any(table is TRACE_CONVERSIONS for table, _col, _cond in RUN_EVENTS.columns)


async def test_dispatch_claims_uploaded_groups_and_starts_workflows() -> None:
    """Dispatcher claims unowned uploaded groups and starts idempotent workflows."""
    group = _group(status=TraceGroupStatus.UPLOADED.value, deployment=None)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    claimed: list[str] = []

    async def capture_execute(stmt: sa.ClauseElement) -> MagicMock:
        """Record the unowned-upload claim UPDATE and mark the fixture claimed."""
        sql = _sql(stmt)
        if "UPDATE trace_groups" in sql:
            claimed.append(sql)
            group.deployment = "dev"
        return MagicMock()

    session.execute.side_effect = capture_execute
    session.scalars.side_effect = lambda _stmt: (
        [group] if group.deployment == "dev" else []
    )

    client = AsyncMock()
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=AsyncMock(),
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, client, "ge-control", "dev", _session_factory(session)
    )
    with patch("ge_worker.trace_conversions.activity.heartbeat"):
        started = await activities.dispatch()

    assert len(claimed) == 1
    assert "deployment IS NULL" in claimed[0]
    assert "status = 'uploaded'" in claimed[0]
    assert started == 1
    assert group.status == TraceGroupStatus.CONVERTING.value
    client.start_workflow.assert_awaited_once()
    call = client.start_workflow.await_args
    assert call is not None
    assert call.args[0] == "TraceConversionWorkflow"
    assert call.kwargs["id"] == trace_conversion_workflow_id(GROUP_ID)


@pytest.mark.parametrize("organization", [UUID(int=40), None])
async def test_launch_meters_under_the_organization_the_upload_was_admitted_to(
    organization: UUID | None,
) -> None:
    """The recorder files the conversion under the organization the launch gate stored
    on the group; an older group's is left to `attempt_organization`."""
    group = _group(status=TraceGroupStatus.CONVERTING.value)
    group.organization_id = organization
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id="owner-1", name="Demo", created_at=NOW
    )
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.side_effect = [group, folder, group]
    jobs = AsyncMock()
    jobs.run.return_value = EXECUTION
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with patch("ge_worker.trace_conversions.cloud_run_recorder") as recorder:
        await activities.launch(str(GROUP_ID))

    assert recorder.call_args.kwargs["user_id"] == "owner-1"
    assert recorder.call_args.kwargs["organization_id"] == (
        str(organization) if organization else None
    )


async def test_a_deleted_workflows_upload_is_retired_and_not_converted() -> None:
    """Nobody is billed for a machine, and the upload, not masked yet, is given to the
    sweep and no more named."""
    group = _group(status=TraceGroupStatus.CONVERTING)
    folder = TraceFolder(folder_id=FOLDER_ID, former_owner_id="owner-1", name="Demo")
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.side_effect = [group, folder]
    jobs = AsyncMock()
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )

    with patch(
        "ge_worker.trace_conversions.remember_deleted_cas_roots", new=AsyncMock()
    ) as retire:
        assert await activities.launch(str(GROUP_ID)) == ""

    jobs.run.assert_not_awaited()
    assert group.status == TraceGroupStatus.FAILED
    assert group.upload_manifest_digest is None
    retire.assert_awaited_once_with(session, {MANIFEST_DIGEST})


async def test_launch_starts_cloud_run_execution_and_cancels_on_db_error() -> None:
    """Launch sends `GE_TRACE_CONVERT_ORDER`, saves execution, cancels on vanish."""
    group = _group(status=TraceGroupStatus.CONVERTING.value)
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id="owner-1", name="Demo", created_at=NOW
    )
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.side_effect = [group, folder, group]

    jobs = AsyncMock()
    jobs.run.return_value = EXECUTION
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    execution = await activities.launch(str(GROUP_ID))
    assert execution == EXECUTION
    assert group.execution == EXECUTION

    env = jobs.run.await_args.args[0]
    order = TraceConvertOrder.model_validate_json(env[TRACE_CONVERT_ORDER_ENV])
    assert order.group_id == GROUP_ID
    assert order.upload_manifest_digest == MANIFEST_DIGEST
    assert order.cas_bucket == "test-bucket"

    # If the group vanished before execution was persisted, launch cancels and returns
    # the execution so workflow finish confirms stop, retires CAS, and closes metering.
    jobs.cancel.reset_mock()
    session.get.side_effect = [group, folder, None]
    assert await activities.launch(str(GROUP_ID)) == EXECUTION
    jobs.cancel.assert_awaited_once_with(EXECUTION)

    # If DB persistence raises after jobs.run returns, launch cancels and preserves
    # the execution handle in a non-retryable ApplicationError for workflow finish.
    from temporalio.exceptions import ActivityError, ApplicationError, RetryState

    from ge_worker.plugin_runs import STARTED_FAILURE

    jobs.cancel.reset_mock()
    session.get.side_effect = [group, folder, RuntimeError("db down")]
    with pytest.raises(ApplicationError, match="db down") as exc_info:
        await activities.launch(str(GROUP_ID))
    assert exc_info.value.type == STARTED_FAILURE
    assert exc_info.value.non_retryable is True
    assert exc_info.value.details == (EXECUTION,)
    jobs.cancel.assert_awaited_once_with(EXECUTION)

    # TraceConversionWorkflow recovers the execution handle and passes it to finish.
    import asyncio

    wf = TraceConversionWorkflow()
    finished_with: list[tuple[str, Seen, str]] = []

    def fake_start_launch(name: str, *args: Any, **kwargs: Any) -> asyncio.Task[str]:
        """Start a launch task that fails with the persisted-error ApplicationError."""
        del args
        assert name == "trace_conversion_launch"
        assert (
            kwargs["cancellation_type"]
            is workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
        )

        async def _fail() -> str:
            """Raise the Temporal ActivityError wrapping the launch ApplicationError."""
            err = ActivityError(
                "launch failed",
                scheduled_event_id=1,
                started_event_id=2,
                identity="test",
                activity_type=name,
                activity_id="1",
                retry_state=RetryState.NON_RETRYABLE_FAILURE,
            )
            raise err from exc_info.value

        return asyncio.create_task(_fail())

    async def fake_execute(name: str, *args: Any, **kwargs: Any) -> Any:
        """Record the workflow's finish call."""
        del args
        call_args = kwargs["args"]
        if name == "trace_conversion_finish":
            finished_with.append((call_args[0], call_args[1], call_args[2]))
            return None
        raise AssertionError(f"unexpected activity {name}")

    with (
        patch.object(workflow, "start_activity", side_effect=fake_start_launch),
        patch.object(workflow, "execute_activity", side_effect=fake_execute),
    ):
        await wf.run(str(GROUP_ID))

    assert len(finished_with) == 1
    assert finished_with[0][0] == str(GROUP_ID)
    assert finished_with[0][1].state is ExecutionState.FAILED
    assert "db down" in (finished_with[0][1].message or "")
    assert finished_with[0][2] == EXECUTION

    # If the workflow is cancelled while launch is in flight, it cancels launch_handle,
    # waits for the handle/started error, and still passes EXECUTION into finish.
    wf_cancel = TraceConversionWorkflow()
    cancel_finished: list[tuple[str, Seen, str]] = []
    launch_entered = asyncio.Event()
    launch_cancelled = False

    def fake_inflight_launch(name: str, *args: Any, **kwargs: Any) -> asyncio.Task[str]:
        """Simulate an in-flight launch that already started Cloud Run before cancel."""
        del args, kwargs
        assert name == "trace_conversion_launch"

        async def _run() -> str:
            """Wait for cancellation, then return the started execution handle."""
            nonlocal launch_cancelled
            launch_entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                launch_cancelled = True
                return EXECUTION
            return EXECUTION

        return asyncio.create_task(_run())

    async def fake_cancel_execute(name: str, *args: Any, **kwargs: Any) -> Any:
        """Record the workflow's finish call on cancellation."""
        del args
        call_args = kwargs["args"]
        if name == "trace_conversion_finish":
            cancel_finished.append((call_args[0], call_args[1], call_args[2]))
            return None
        raise AssertionError(f"unexpected activity {name}")

    with (
        patch.object(workflow, "start_activity", side_effect=fake_inflight_launch),
        patch.object(workflow, "execute_activity", side_effect=fake_cancel_execute),
    ):
        run_task = asyncio.create_task(wf_cancel.run(str(GROUP_ID)))
        await launch_entered.wait()
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    assert launch_cancelled is True
    assert len(cancel_finished) == 1
    assert cancel_finished[0][0] == str(GROUP_ID)
    assert cancel_finished[0][1].state is ExecutionState.CANCELLED
    assert cancel_finished[0][2] == EXECUTION


async def test_poll_cancels_execution_when_group_was_deleted() -> None:
    """If the trace group was deleted mid-conversion, poll cancels its Cloud Run job."""
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    jobs = AsyncMock()
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    seen = await activities.poll(str(GROUP_ID), EXECUTION)
    assert seen.state is ExecutionState.CANCELLED
    jobs.cancel.assert_awaited_once_with(EXECUTION)


async def test_finish_inserts_lanes_retires_manifest_and_notifies() -> None:
    """Finish inserts lanes topologically, retires raw manifest, notifies folder."""
    # Deliberately supply child before lead in JSON to verify topological ordering.
    result = TraceConvertResult(
        ok=True,
        lanes=[
            ConvertedLane(
                lane_id=GRAND_ID,
                parent_lane_id=CHILD_ID,
                agent_id="t-grand",
                harness="codex",
                native_digest=NATIVE_3,
                atif_digest=None,
                event_count=0,
                started_at=None,
                ended_at=None,
                depth=2,
            ),
            ConvertedLane(
                lane_id=CHILD_ID,
                parent_lane_id=LEAD_ID,
                agent_id="t-child",
                harness="codex",
                native_digest=NATIVE_2,
                atif_digest=None,
                event_count=0,
                started_at=None,
                ended_at=None,
                depth=1,
            ),
            ConvertedLane(
                lane_id=LEAD_ID,
                parent_lane_id=None,
                agent_id="t-lead",
                harness="codex",
                native_digest=NATIVE_1,
                atif_digest=ATIF_1,
                event_count=4,
                started_at=NOW,
                ended_at=NOW,
                depth=0,
            ),
        ],
    )
    named = _FakeNamed({result_name(GROUP_ID): result.model_dump_json().encode()})
    group = _group(status=TraceGroupStatus.CONVERTING.value, execution=EXECUTION)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.begin_nested = MagicMock(return_value=_session_factory(session)())
    session.get.return_value = group

    added: list[TraceLane] = []
    session.add.side_effect = lambda obj: (
        added.append(obj) if isinstance(obj, TraceLane) else None
    )
    session.add_all.side_effect = lambda objs: added.extend(
        obj for obj in objs if isinstance(obj, TraceLane)
    )

    jobs = AsyncMock()
    jobs.get.return_value = ExecutionView(
        name=EXECUTION, state=ExecutionState.SUCCEEDED
    )
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch(
            "ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()
        ) as close_meter,
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.SUCCEEDED), EXECUTION
        )

    assert group.status == TraceGroupStatus.READY.value
    assert group.failure is None
    assert group.lane_count == 3
    assert group.upload_manifest_digest is None
    assert group.execution is None
    assert group.look_at is None
    # Lanes inserted in strict parent-before-child topological order.
    assert [lane.lane_id for lane in added] == [LEAD_ID, CHILD_ID, GRAND_ID]
    assert [lane.depth for lane in added] == [0, 1, 2]
    # Raw upload manifest retired for CAS sweep (D4).
    remember_roots.assert_awaited_once()
    assert remember_roots.await_args.args[1] == {MANIFEST_DIGEST}
    # Live event emitted through the shared `notify_trace_folder` helper.
    from ge_api.services import live_changes
    from ge_worker import trace_conversions

    assert trace_conversions.notify_trace_folder is live_changes.notify_trace_folder
    notifies = [
        _sql(call.args[0])
        for call in session.execute.await_args_list
        if "pg_notify" in _sql(call.args[0])
    ]
    assert len(notifies) == 1
    assert LIVE_CHANNEL in notifies[0]
    assert f"trace_folder:{FOLDER_ID}" in notifies[0]
    assert "trace_folders:" in notifies[0]
    assert f"trace_group:{GROUP_ID}" not in notifies[0]
    close_meter.assert_awaited_once()


async def test_finish_on_deleted_group_retains_published_lane_digests() -> None:
    """If the group was deleted mid-run, finish retains published lane CAS roots."""
    result = TraceConvertResult(
        ok=True,
        lanes=[
            ConvertedLane(
                lane_id=LEAD_ID,
                parent_lane_id=None,
                agent_id="lead",
                harness="harbor",
                native_digest=NATIVE_1,
                atif_digest=ATIF_1,
                event_count=1,
                started_at=None,
                ended_at=None,
                depth=0,
            )
        ],
    )
    named = _FakeNamed({result_name(GROUP_ID): result.model_dump_json().encode()})
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.get.return_value = None
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=AsyncMock(),
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.SUCCEEDED), EXECUTION
        )
    remember_roots.assert_awaited_once()
    assert remember_roots.await_args.args[1] == {NATIVE_1, ATIF_1}


async def test_workflow_waits_without_timers_until_woken() -> None:
    """`TraceConversionWorkflow` polls once, waits without timers, then finishes."""
    wf = TraceConversionWorkflow()
    calls: list[str] = []
    polls = iter(
        [Seen(state=ExecutionState.RUNNING), Seen(state=ExecutionState.SUCCEEDED)]
    )
    waited_timeouts: list[object] = []

    import asyncio

    def fake_start_activity(name: str, *args: Any, **kwargs: Any) -> asyncio.Task[str]:
        """Start a launch task returning `EXECUTION` without a Temporal server."""
        del args, kwargs
        calls.append(name)

        async def _done() -> str:
            """Return the mock execution handle."""
            return EXECUTION

        return asyncio.create_task(_done())

    async def fake_execute_activity(name: str, *args: Any, **kwargs: Any) -> Any:
        """Script workflow activities without a Temporal server."""
        del args, kwargs
        calls.append(name)
        if name == "trace_conversion_poll":
            return next(polls)
        if name == "trace_conversion_finish":
            return None
        raise AssertionError(f"unexpected activity {name}")

    async def fake_wait_condition(pred: Any, *, timeout: Any = None) -> None:
        """Record timeout (must be None) and trigger `wake()` once."""
        waited_timeouts.append(timeout)
        assert not pred()
        wf.wake()
        assert pred()

    with (
        patch.object(workflow, "start_activity", side_effect=fake_start_activity),
        patch.object(workflow, "execute_activity", side_effect=fake_execute_activity),
        patch.object(workflow, "wait_condition", side_effect=fake_wait_condition),
    ):
        await wf.run(str(GROUP_ID))

    assert calls == [
        "trace_conversion_launch",
        "trace_conversion_poll",
        "trace_conversion_poll",
        "trace_conversion_finish",
    ]
    assert waited_timeouts == [None]


async def test_finish_failure_marks_group_failed_retires_manifest_and_notifies() -> (
    None
):
    """On failed conversion, finish scrubs failure, retires manifest, and notifies."""
    raw_secret = "ghp_1234567890abcdef1234567890abcdef1234"
    result = TraceConvertResult(ok=False, error=f"bad manifest token={raw_secret}")
    named = _FakeNamed({result_name(GROUP_ID): result.model_dump_json().encode()})
    group = _group(status=TraceGroupStatus.CONVERTING.value, execution=EXECUTION)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.return_value = group
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=AsyncMock(),
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.SUCCEEDED), EXECUTION
        )
    assert group.status == TraceGroupStatus.FAILED.value
    assert group.failure is not None
    assert raw_secret not in group.failure
    assert group.upload_manifest_digest is None
    assert group.execution is None
    remember_roots.assert_awaited_once()
    assert remember_roots.await_args.args[1] == {MANIFEST_DIGEST}
    notifies = [
        _sql(call.args[0])
        for call in session.execute.await_args_list
        if "pg_notify" in _sql(call.args[0])
    ]
    assert len(notifies) == 1
    assert f"trace_folder:{FOLDER_ID}" in notifies[0]


async def test_finish_without_a_handle_stops_the_launch_its_attempt_marks() -> None:
    """STA-456: a worker that died after `:run` left no handle on the group; finish
    finds the execution by the group's open attempt, stops it, and closes it."""
    key = trace_conversion_attempt_key(str(GROUP_ID))
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        subject_kind="trace_group",
        subject_id=str(GROUP_ID),
        started_at=NOW,
    )
    jobs = LeakedJobs(key, EXECUTION)
    group = _group(status=TraceGroupStatus.CONVERTING.value)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.return_value = group
    session.scalar.return_value = None
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots", new=AsyncMock()
        ),
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()) as close,
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.FAILED, message="lost"), ""
        )

    assert jobs.cancelled == [EXECUTION]
    close.assert_awaited_once()
    assert close.await_args.args[2:] == (key, EXECUTION)
    assert jobs.asked == [key]
    assert group.status == TraceGroupStatus.FAILED.value


def test_trace_group_ddl_and_conversion_migration_on_sta_281() -> None:
    """`TraceGroup` table and migration add nullable deployment, execution, look_at."""
    cols = TraceGroup.__table__.columns
    for name in ("deployment", "execution", "look_at"):
        assert name in cols
        assert cols[name].nullable is True
    assert isinstance(cols["deployment"].type, sa.Text)
    assert isinstance(cols["execution"].type, sa.Text)
    assert isinstance(cols["look_at"].type, sa.DateTime)
    assert cols["look_at"].type.timezone is True

    spec = importlib.util.spec_from_file_location(
        "migration_20261204_trace_conversion_columns", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "7e37fc4bba18"

    added: list[tuple[str, str]] = []
    dropped: list[tuple[str, str]] = []
    fake_op = MagicMock()
    fake_op.add_column.side_effect = lambda t, c: added.append((t, c.name))
    fake_op.drop_column.side_effect = lambda t, c: dropped.append((t, c))
    with patch.object(module, "op", fake_op):
        module.upgrade()
        module.downgrade()
    assert added == [
        ("trace_groups", "deployment"),
        ("trace_groups", "execution"),
        ("trace_groups", "look_at"),
    ]
    assert dropped == [
        ("trace_groups", "look_at"),
        ("trace_groups", "execution"),
        ("trace_groups", "deployment"),
    ]
    assert not fake_op.execute.called
    # Verify async event loop sanity without real DB.
    assert asyncio.get_event_loop_policy() is not None


async def test_finish_ignores_already_ready_row_and_retires_partial_digests() -> None:
    """`finish` leaves a READY row untouched and retires partial digests on error."""
    ready_group = _group(status=TraceGroupStatus.READY, execution=None)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.scalar.return_value = None
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))
    session.get.return_value = ready_group
    named = _FakeNamed()
    jobs = AsyncMock()
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch(
            "ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()
        ) as close_meter,
    ):
        await activities.finish(str(GROUP_ID), Seen(state=ExecutionState.CANCELLED), "")
    assert ready_group.status == TraceGroupStatus.READY
    assert ready_group.failure is None
    remember_roots.assert_not_awaited()
    # Even when launch never returned an execution handle, metering still closes.
    close_meter.assert_awaited_once()
    assert close_meter.await_args is not None
    assert close_meter.await_args.args[3] == ""

    partial_digest = "sha256:" + "9" * 64
    failed_result = TraceConvertResult(
        ok=False, error="put failed", published_digests=[partial_digest]
    )
    named.files[result_name(GROUP_ID)] = failed_result.model_dump_json().encode()
    converting = _group(status=TraceGroupStatus.CONVERTING, execution=EXECUTION)
    session2 = AsyncMock(spec=AsyncSession)
    session2.begin = MagicMock(return_value=_session_factory(session2)())
    session2.get.return_value = converting
    deps2 = SimpleNamespace(
        sessions=_session_factory(session2),
        jobs=jobs,
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities2 = TraceConversionActivities(
        deps2, AsyncMock(), "ge-control", "dev", _session_factory(session2)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots2,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities2.finish(
            str(GROUP_ID), Seen(state=ExecutionState.SUCCEEDED), EXECUTION
        )
    assert converting.status == TraceGroupStatus.FAILED
    assert remember_roots2.await_args is not None
    assert remember_roots2.await_args.args[1] == {MANIFEST_DIGEST, partial_digest}


async def test_dispatch_without_deps_skips_claim_and_finish_catches_db_error() -> None:
    """Unconfigured workers skip unassigned rows; lane constraint errors mark failed."""
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.scalars.return_value = []
    activities = TraceConversionActivities(
        None, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    started = await activities.dispatch()
    assert started == 0
    # Unconfigured worker must not run UPDATE trace_groups SET deployment=...
    assert session.execute.await_count == 0

    result = TraceConvertResult(
        ok=True,
        lanes=[
            ConvertedLane(
                lane_id=LEAD_ID,
                parent_lane_id=None,
                agent_id="lead",
                harness="codex",
                native_digest=NATIVE_1,
                atif_digest=ATIF_1,
                event_count=1,
                started_at=NOW,
                ended_at=NOW,
                depth=0,
            )
        ],
    )
    named = _FakeNamed({result_name(GROUP_ID): result.model_dump_json().encode()})
    group = _group(status=TraceGroupStatus.CONVERTING, execution=EXECUTION)
    session2 = AsyncMock(spec=AsyncSession)
    session2.begin = MagicMock(return_value=_session_factory(session2)())
    session2.begin_nested = MagicMock(return_value=_session_factory(session2)())
    session2.get.return_value = group
    session2.flush.side_effect = sa.exc.IntegrityError(
        "INSERT INTO trace_lanes", {}, Exception("check constraint violated")
    )
    deps = SimpleNamespace(
        sessions=_session_factory(session2),
        jobs=AsyncMock(),
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities2 = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session2)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities2.finish(
            str(GROUP_ID), Seen(state=ExecutionState.SUCCEEDED), EXECUTION
        )
    assert group.status == TraceGroupStatus.FAILED
    assert group.failure is not None
    assert remember_roots.await_args is not None
    assert remember_roots.await_args.args[1] == {MANIFEST_DIGEST, NATIVE_1, ATIF_1}


async def test_finish_stops_execution_before_reading_result_and_retries_running() -> (
    None
):
    """Non-SUCCEEDED finish cancels and confirms stopped before reading/deleting."""
    events: list[str] = []

    class _OrderedNamed(_FakeNamed):
        """Track read/delete ordering relative to job cancel/get."""

        async def read(self, name: str) -> bytes:
            """Record read before delegating."""
            events.append("named.read")
            return await super().read(name)

        async def delete_prefix(self, prefix: str) -> int:
            """Record delete before delegating."""
            events.append("named.delete_prefix")
            return await super().delete_prefix(prefix)

    result = TraceConvertResult(
        ok=False, error="cancelled", published_digests=[NATIVE_1]
    )
    named = _OrderedNamed({result_name(GROUP_ID): result.model_dump_json().encode()})
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.get.return_value = None

    jobs = AsyncMock()

    async def cancel_job(_name: str) -> None:
        """Record cancel call."""
        events.append("jobs.cancel")

    async def get_running(_name: str) -> ExecutionView:
        """Simulate execution still stopping."""
        events.append("jobs.get")
        return ExecutionView(name=EXECUTION, state=ExecutionState.RUNNING)

    jobs.cancel.side_effect = cancel_job
    jobs.get.side_effect = get_running
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with pytest.raises(RuntimeError, match="still stopping"):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.CANCELLED), EXECUTION
        )
    assert events == ["jobs.cancel", "jobs.get"]
    assert result_name(GROUP_ID) in named.files

    events.clear()

    async def get_cancelled(_name: str) -> ExecutionView:
        """Simulate confirmed stopped execution."""
        events.append("jobs.get")
        return ExecutionView(name=EXECUTION, state=ExecutionState.CANCELLED)

    jobs.get.side_effect = get_cancelled
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.CANCELLED), EXECUTION
        )
    assert events == ["jobs.cancel", "jobs.get", "named.read", "named.delete_prefix"]
    assert remember_roots.await_args is not None
    assert remember_roots.await_args.args[1] == {NATIVE_1}


async def test_mark_cloud_run_looks_includes_converting_trace_groups() -> None:
    """`JobService.mark_cloud_run_looks` wakes converting trace groups on lost event."""
    from ge_worker.service import JobService

    session = AsyncMock(spec=AsyncSession)
    empty = MagicMock()
    empty.all.return_value = []
    trace_rows = MagicMock()
    trace_rows.all.return_value = [(GROUP_ID, EXECUTION, None)]
    # Analysis -> [], TaskQaSession -> [], TraceGroup -> [(GROUP_ID, EXECUTION, None)],
    # then UPDATE trace_groups SET look_at=now().
    session.execute.side_effect = [empty, empty, trace_rows, MagicMock()]
    jobs = AsyncMock()
    jobs.executions.return_value = {
        EXECUTION: ExecutionView(name=EXECUTION, state=ExecutionState.SUCCEEDED)
    }
    svc = object.__new__(JobService)
    svc._sessionmaker = _session_factory(session)
    svc.cloud_run_jobs = jobs
    svc._settings = SimpleNamespace(deployment="dev", run_events_subscription="")
    svc._services = SimpleNamespace(settings=svc._settings)

    due = await svc.mark_cloud_run_looks()
    assert due == [GROUP_ID]
    update_sql = _sql(session.execute.await_args_list[-1].args[0])
    assert "UPDATE trace_groups" in update_sql
    assert "look_at" in update_sql


async def test_finish_retires_create_only_checkpoint_digests_without_result_json() -> (
    None
):
    """If the job dies before writing result.json, finish retires checkpoint digests."""
    ckpt = checkpoint_name(GROUP_ID, 0)
    named = _FakeNamed({ckpt: json.dumps([NATIVE_1, ATIF_1]).encode("utf-8")})
    group = _group(status=TraceGroupStatus.CONVERTING, execution=EXECUTION)
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(return_value=_session_factory(session)())
    session.get.return_value = group
    jobs = AsyncMock()
    jobs.get.return_value = ExecutionView(name=EXECUTION, state=ExecutionState.FAILED)
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=named,
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch(
            "ge_worker.trace_conversions.remember_deleted_cas_roots",
            new=AsyncMock(),
        ) as remember_roots,
        patch("ge_worker.trace_conversions.close_cloud_run", new=AsyncMock()),
    ):
        await activities.finish(
            str(GROUP_ID), Seen(state=ExecutionState.FAILED, message="oom"), EXECUTION
        )
    assert group.status == TraceGroupStatus.FAILED
    assert remember_roots.await_args is not None
    assert remember_roots.await_args.args[1] == {MANIFEST_DIGEST, NATIVE_1, ATIF_1}
    assert named.deleted == [result_prefix(GROUP_ID)]
    assert named.files == {}


@LAUNCH_CANCELS
async def test_launch_cancel_during_persist_is_a_user_cancel_only_when_asked(
    details, failure_type, message
) -> None:
    """STA-457: a cancel while saving `row.execution` stops the execution; only one the
    workflow asked for raises `STARTED_CANCELLED`, and a drain fails saying why."""
    from temporalio.exceptions import ApplicationError

    group = _group(status=TraceGroupStatus.CONVERTING.value)
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id="owner-1", name="Demo", created_at=NOW
    )
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.side_effect = [group, folder, asyncio.CancelledError()]
    jobs = AsyncMock()
    jobs.run.return_value = EXECUTION
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch("temporalio.activity.cancellation_details", return_value=details),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await activities.launch(str(GROUP_ID))
    assert exc_info.value.type == failure_type
    assert exc_info.value.message == (message or "CancelledError")
    assert exc_info.value.non_retryable is True
    assert exc_info.value.details == (EXECUTION,)
    jobs.cancel.assert_awaited_once_with(EXECUTION)


@LAUNCH_CANCELS
async def test_launch_db_error_with_cancelled_cleanup_is_a_user_cancel_only_when_asked(
    details, failure_type, message
) -> None:
    """A DB failure whose `jobs.cancel` is cancelled files as a user cancel only when
    the workflow asked; a drain stays `STARTED_FAILURE` and names why (STA-457)."""
    from temporalio.exceptions import ApplicationError

    group = _group(status=TraceGroupStatus.CONVERTING.value)
    folder = TraceFolder(
        folder_id=FOLDER_ID, owner_id="owner-1", name="Demo", created_at=NOW
    )
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _session_factory(session)())
    session.get.side_effect = [group, folder, RuntimeError("db down")]
    jobs = AsyncMock()
    jobs.run.return_value = EXECUTION
    jobs.cancel.side_effect = asyncio.CancelledError("stop")
    deps = SimpleNamespace(
        sessions=_session_factory(session),
        jobs=jobs,
        named=_FakeNamed(),
        cas_bucket="test-bucket",
        cas_project="test-project",
    )
    activities = TraceConversionActivities(
        deps, AsyncMock(), "ge-control", "dev", _session_factory(session)
    )
    with (
        patch("temporalio.activity.cancellation_details", return_value=details),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await activities.launch(str(GROUP_ID))
    assert exc_info.value.type == failure_type
    assert exc_info.value.message == (
        f"db down; cancellation failed: {message or 'stop'}"
    )
    assert exc_info.value.non_retryable is True
    assert exc_info.value.details == (EXECUTION,)
    jobs.cancel.assert_awaited_once_with(EXECUTION)
