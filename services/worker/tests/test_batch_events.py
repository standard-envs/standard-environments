"""The event consumer: a Batch or Cloud Run message sets its row's look, is acked
after the commit, and wakes the workflow once. Fixtures are U1's recorded messages."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from google.api_core.exceptions import DeadlineExceeded
from google.pubsub_v1.types import PubsubMessage, PullResponse, ReceivedMessage
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    GatewayCallRecord,
    JobSubmission,
    SeKeyAccess,
    User,
)
from ge_api.db.tables.identity import ApiKey
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.api_keys import list_own_keys_with_gateway_access
from ge_core.adapters.cloud_run_jobs import ExecutionState, ExecutionView
from ge_core.gcp_batch.handle import batch_job_id
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.models.user import Role
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JOBS, PLUGIN_RUNS, TASK_QA
from ge_worker.batch_events import (
    BATCH_EVENTS,
    GATEWAY_CALL_EVENTS,
    PLUGIN_BATCH_EVENTS,
    RELAY_EVENTS,
    RUN_EVENTS,
    EventConsumer,
    PubSubSubscription,
    Received,
    _call_record_row,
    batch_job_row,
    call_record_notice,
    cloud_run_execution,
    plugin_batch_job,
)
from ge_worker.service import JobService

DATA = Path(__file__).parent / "data"
DEPLOYMENT = "events-test"
PLUGIN_JOB = "projects/general-envs-poc-20260824/locations/us-east1/jobs/ge-plugin-run"
OK_EXECUTION = f"{PLUGIN_JOB}/executions/ge-plugin-run-8kjlc"
SESSION_EXECUTION = f"{PLUGIN_JOB}/executions/ge-plugin-run-m9b6t"


def _recorded() -> list[dict[str, Any]]:
    """Every message U1 pulled, as Batch published it."""
    text = (DATA / "batch_events" / "batch-messages.jsonl").read_text()
    return [json.loads(line)["message"] for line in text.split("\n") if line]


def _task_fixture() -> list[Received]:
    """U1's recorded task-level messages: they carry no `JobName`."""
    return [
        Received(f"task-{i}", dict(m["attributes"]), base64.b64decode(m["data"]))
        for i, m in enumerate(_recorded())
        if m["attributes"]["Type"] == "TASK_STATE_CHANGED"
    ]


def _batch_fixture(job_id: UUID | None = None) -> list[Received]:
    """U1's recorded `ok`-job state messages, as Batch sends them; with *job_id* the
    `JobName` is rewritten to the name the app gives that job's agent phase."""
    messages = []
    for message in _recorded():
        attributes = dict(message["attributes"])
        if not attributes.get("JobName", "").endswith("ge-probe-ok-125433"):
            continue
        if job_id is not None:
            project, region = "453345977606", "us-east1"
            attributes["JobName"] = (
                f"projects/{project}/locations/{region}/jobs/"
                f"{batch_job_id(job_id, BatchPhase.AGENT)}"
            )
        messages.append(
            Received(
                f"ack-{len(messages)}", attributes, base64.b64decode(message["data"])
            )
        )
    return messages


def _run_fixture(name: str) -> Received:
    """A recorded Cloud Run audit entry, as the log sink publishes it."""
    return Received("ack-run", {}, (DATA / "run_events" / name).read_bytes())


class FakeSubscription:
    """A subscription that serves scripted batches and records acks and nacks."""

    def __init__(self, *batches: list[Received]) -> None:
        """Serve *batches* in order."""
        self.batches = list(batches)
        self.acked: list[str] = []
        self.nacked: list[str] = []

    async def pull(self) -> list[Received]:
        """The next scripted batch, then none."""
        return self.batches.pop(0) if self.batches else []

    async def ack(self, ack_ids) -> None:  # noqa: ANN001
        """Record the ack."""
        self.acked.extend(ack_ids)

    async def nack(self, ack_ids) -> None:  # noqa: ANN001
        """Record the nack."""
        self.nacked.extend(ack_ids)


class Waker:
    """Records each wake the consumer asks for; fails as scripted."""

    def __init__(self, fail: bool = False) -> None:
        """Fail every wake when *fail*."""
        self.calls: list[tuple[Any, list[Any]]] = []
        self.fail = fail

    async def __call__(self, ids: list[Any], table: Any) -> int:
        """Record the wake of *ids* in *table*."""
        self.calls.append((table, sorted(ids, key=str)))
        if self.fail:
            raise ConnectionError("temporal is unreachable")
        return len(ids)


@pytest.fixture
def sessions(isolated_engine: AsyncEngine) -> async_sessionmaker:
    """Sessions over the test's isolated database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


def _consumer(sessions, wake: Waker) -> EventConsumer:  # noqa: ANN001
    """A consumer over the test database that wakes through *wake*."""
    return EventConsumer(sessions, DEPLOYMENT, wake, [])


async def _job(
    sessions,  # noqa: ANN001
    *,
    deployment: str = DEPLOYMENT,
    status: RunStatus = RunStatus.RUNNING,
    run_id: str | None = "run-1",
) -> UUID:
    """A gcpbatch job row as the API submits it."""
    job_id = uuid4()
    async with sessions() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=status,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=3,
                deployment=deployment,
                workflow_run_id=run_id,
            )
        )
        await session.commit()
    return job_id


async def _look(sessions, model, key, value):  # noqa: ANN001, ANN202
    """A row's `look_at`."""
    async with sessions() as session:
        return await session.scalar(sa.select(model.look_at).where(key == value))


# -- message to row: Batch ---------------------------------------------------------


def test_every_recorded_batch_message_names_its_job_once_it_carries_our_name() -> None:
    """R4: the `JobName` attribute U1 recorded maps to the job row; the recorded probe
    jobs are not ours (`ge-probe-*`), so the same messages renamed are."""
    assert [batch_job_row(m) for m in _batch_fixture()] == [None, None]
    job_id = uuid4()
    renamed = _batch_fixture(job_id)
    assert [m.attributes["NewJobState"] for m in renamed] == ["SCHEDULED", "SUCCEEDED"]
    assert {batch_job_row(m) for m in renamed} == {job_id}


@pytest.mark.parametrize("phase", list(BatchPhase))
@pytest.mark.parametrize("attempt", [0, 1, 12])
def test_every_name_the_app_builds_for_a_batch_job_parses_back(
    phase: BatchPhase, attempt: int
) -> None:
    """R4: each phase and retry attempt `batch_job_id` names maps back to its job."""
    job_id = uuid4()
    name = f"projects/1/locations/us-east1/jobs/{batch_job_id(job_id, phase, attempt)}"
    assert batch_job_row(Received("a", {"JobName": name}, b"")) == job_id


def test_skill2env_names_parse_and_foreign_or_malformed_ones_do_not() -> None:
    """Skill2Env's shape parses; a foreign, truncated or misspelt name names no job."""
    job_id = uuid4()
    prefix = "projects/1/locations/us-east1/jobs/"

    def row(name: str) -> UUID | None:
        """The job a Batch job named *name* belongs to."""
        return batch_job_row(Received("a", {"JobName": prefix + name}, b""))

    assert row(f"ge-s2e-{job_id.hex}-generation") == job_id
    assert row(f"ge-s2e-{job_id.hex[:20]}") is None
    assert row(f"ge-{job_id}-agent-r2x") is None
    assert row(f"ge-{job_id}-nonsense") is None
    assert row(f"{job_id}-agent") is None
    assert row("something-else") is None
    assert batch_job_row(Received("a", {}, b"")) is None


# -- message to row: Cloud Run -----------------------------------------------------


def test_a_recorded_completion_entry_names_its_full_execution() -> None:
    """R8: the entry's project, location, job and execution rebuild the name a launch
    stores on the row."""
    ok = cloud_run_execution(_run_fixture("cloudrun-ge-plugin-run-ok.json"))
    assert ok == OK_EXECUTION
    failed = cloud_run_execution(_run_fixture("cloudrun-ge-plugin-run-fail.json"))
    assert failed == SESSION_EXECUTION


def test_an_entry_that_is_not_an_execution_completion_names_none() -> None:
    """Another method or a payload that is not an audit entry names no execution."""
    entry = json.loads(
        (DATA / "run_events" / "cloudrun-ge-plugin-run-ok.json").read_text()
    )
    entry["protoPayload"]["methodName"] = "/Jobs.UpdateJob"
    assert cloud_run_execution(Received("a", {}, json.dumps(entry).encode())) is None
    assert cloud_run_execution(Received("a", {}, b"not json")) is None
    assert cloud_run_execution(Received("a", {}, b"[1]")) is None


# -- the consumer ------------------------------------------------------------------


async def test_a_batch_of_messages_sets_one_look_acks_after_it_and_wakes_the_job_once(
    sessions,
) -> None:
    """R4, R6: both recorded states of one job, and a duplicate of the first, cost one
    look and one wake; every message is acked after the commit."""
    job_id = await _job(sessions)
    messages = _batch_fixture(job_id)
    messages.append(Received("ack-dup", messages[0].attributes, messages[0].data))
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(BATCH_EVENTS, sub, messages)

    assert await _look(sessions, JobSubmission, JobSubmission.job_id, job_id)
    assert wake.calls == [(JOBS, [job_id])]
    assert sub.acked == ["ack-0", "ack-1", "ack-dup"] and sub.nacked == []


async def test_a_message_for_another_deployments_job_or_no_job_is_acked_and_dropped(
    sessions,
) -> None:
    """R12: a shared topic carries every stack's jobs; only ours are written."""
    foreign = await _job(sessions, deployment="somebody-else")
    unknown = uuid4()
    messages = [*_batch_fixture(foreign), *_batch_fixture(unknown)]
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(BATCH_EVENTS, sub, messages)

    assert await _look(sessions, JobSubmission, JobSubmission.job_id, foreign) is None
    assert wake.calls == []
    assert len(sub.acked) == len(messages)


@pytest.mark.parametrize(
    ("status", "run_id"),
    [(RunStatus.SUCCEEDED, "run-1"), (RunStatus.RUNNING, None)],
    ids=["finished", "unowned"],
)
async def test_only_an_active_owned_row_gets_a_look(sessions, status, run_id) -> None:
    """A finished row, or one no workflow owns, gets no look; the message is acked."""
    job_id = await _job(sessions, status=status, run_id=run_id)
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(BATCH_EVENTS, sub, _batch_fixture(job_id))

    assert await _look(sessions, JobSubmission, JobSubmission.job_id, job_id) is None
    assert wake.calls == [] and len(sub.acked) == 2


async def test_an_unparseable_message_is_acked_and_logged(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """U1's task-level messages carry no `JobName`; they and a foreign job are acked."""
    messages = [*_task_fixture(), *_batch_fixture()]
    assert _task_fixture()
    sub, wake = FakeSubscription(), Waker()
    with caplog.at_level(logging.INFO, logger="ge_worker.batch_events"):
        await _consumer(sessions, wake).handle(BATCH_EVENTS, sub, messages)
    assert wake.calls == []
    assert sorted(sub.acked) == sorted(m.ack_id for m in messages)
    named = [r for r in caplog.records if "not ours or unparseable" in r.getMessage()]
    assert len(named) == len(messages)


async def test_a_dropped_message_logs_only_scrubbed_text(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """A message's attributes are outside text, like all text this module logs."""
    canary = "sk-ant-api03-" + "Q7" * 24
    message = Received("ack-1", {"JobName": f"projects/p/jobs/{canary}"}, b"")
    with caplog.at_level(logging.INFO, logger="ge_worker.batch_events"):
        await _consumer(sessions, Waker()).handle(
            BATCH_EVENTS, FakeSubscription(), [message]
        )
    assert "not ours or unparseable" in caplog.text
    assert canary not in caplog.text


class AsyncSubscriber:
    """`SubscriberAsyncClient`'s calls as the subscription uses them, answering with
    the client's own response type."""

    def __init__(self, response: PullResponse | Exception) -> None:
        """Answer every pull with *response*, raising it when it is an exception."""
        self.response, self.calls = response, []

    async def pull(self, *, request: dict[str, Any], timeout: float) -> PullResponse:
        """Record the pull, then return or raise the scripted response."""
        self.calls.append(("pull", request))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def acknowledge(self, *, request: dict[str, Any]) -> None:
        """Record the ack request."""
        self.calls.append(("ack", request))

    async def modify_ack_deadline(self, *, request: dict[str, Any]) -> None:
        """Record the nack request."""
        self.calls.append(("nack", request))


async def test_the_subscription_awaits_the_async_client_for_every_call() -> None:
    """A long pull holds no thread of the pool every `to_thread` shares, and a stop
    cancels it at once."""
    path = "projects/general-envs-poc-20260824/subscriptions/ge-batch-events-prod"
    message = PubsubMessage(data=b"{}", attributes={"JobName": "jobs/ge-x"})
    client = AsyncSubscriber(
        PullResponse(received_messages=[ReceivedMessage(ack_id="a", message=message)])
    )
    sub = PubSubSubscription(client, path)

    assert await sub.pull() == [Received("a", {"JobName": "jobs/ge-x"}, b"{}")]
    await sub.ack(["a"])
    await sub.nack(["b"])

    assert [name for name, _ in client.calls] == ["pull", "ack", "nack"]
    assert client.calls[1][1] == {"subscription": path, "ack_ids": ["a"]}
    assert client.calls[2][1]["ack_deadline_seconds"] == 0


async def test_a_quiet_subscription_pulls_nothing() -> None:
    """Pub/Sub ends a long pull with nothing to deliver as a deadline."""
    client = AsyncSubscriber(DeadlineExceeded("quiet"))
    assert await PubSubSubscription(client, "subscription").pull() == []


async def test_a_database_failure_acks_nothing_and_returns_the_batch(
    sessions, monkeypatch
) -> None:
    """The commit is what makes an ack safe: without it every message is nacked."""
    job_id = await _job(sessions)
    consumer = _consumer(sessions, Waker())

    async def broken(route, names):  # noqa: ANN001, ANN202
        """A commit that cannot reach the database."""
        raise ConnectionError("database is unreachable")

    monkeypatch.setattr(consumer, "_commit", broken)
    sub = FakeSubscription()
    with pytest.raises(ConnectionError):
        await consumer.handle(BATCH_EVENTS, sub, _batch_fixture(job_id))
    assert sub.acked == [] and sub.nacked == ["ack-0", "ack-1"]


async def test_unreachable_temporal_still_acks_and_leaves_the_look_for_the_dispatcher(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """R2: the look is committed first, so a failed wake costs one dispatcher pass."""
    job_id = await _job(sessions)
    sub, wake = FakeSubscription(), Waker(fail=True)

    await _consumer(sessions, wake).handle(BATCH_EVENTS, sub, _batch_fixture(job_id))

    assert sub.acked == ["ack-0", "ack-1"]
    assert await _look(sessions, JobSubmission, JobSubmission.job_id, job_id)
    assert len(wake.calls) == 1


async def test_the_loop_survives_a_failed_batch_and_handles_the_next(
    sessions, monkeypatch
) -> None:
    """A fault acks nothing, backs off, and the redelivered batch is handled."""
    from ge_worker import batch_events

    monkeypatch.setattr(batch_events, "_RETRY_SECONDS", 0.01)
    job_id = await _job(sessions)
    wake = Waker()
    consumer = _consumer(sessions, wake)
    stop = asyncio.Event()
    calls = 0
    real = consumer._commit

    async def flaky(route, names):  # noqa: ANN001, ANN202
        """A commit that fails once, then works."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database is unreachable")
        stop.set()
        return await real(route, names)

    monkeypatch.setattr(consumer, "_commit", flaky)
    messages = _batch_fixture(job_id)
    sub = FakeSubscription(messages, messages)
    consumer._subscriptions = [(BATCH_EVENTS, sub)]

    await asyncio.wait_for(consumer.run(stop), 5)

    assert sub.nacked == ["ack-0", "ack-1"]
    assert sub.acked == ["ack-0", "ack-1"]
    assert wake.calls == [(JOBS, [job_id])]


# -- Cloud Run completion ----------------------------------------------------------


async def _plugin_run(  # noqa: ANN202
    sessions,  # noqa: ANN001
    execution: str,
    *,
    status=AnalysisStatus.QUEUED,  # noqa: ANN001
) -> UUID:
    """A launched plugin analysis whose workflow is following *execution*."""
    async with sessions() as session:
        if await session.get(User, "events-user") is None:
            session.add(User(user_id="events-user", role=Role.ADMIN, is_active=True))
            await session.flush()
        row = Analysis(
            target_kind=AnalysisTarget.JOBS,
            producer="run-analysis@0",
            submitted_by="events-user",
            status=status,
            agent="codex",
            deployment=DEPLOYMENT,
            execution=execution,
        )
        session.add(row)
        await session.commit()
        return row.analysis_id


async def _qa_session(sessions, execution: str, status: str = "running") -> UUID:  # noqa: ANN001
    """A Task QA generation following *execution*."""
    async with sessions() as session:
        if await session.get(User, "events-user") is None:
            session.add(User(user_id="events-user", role=Role.ADMIN, is_active=True))
            await session.flush()
        row = TaskQaSession(
            owner_id="events-user",
            plugin_version="0.1.0",
            agent="codex",
            model="gpt-6-luna",
            status=status,
            generation=2,
            deployment=DEPLOYMENT,
            execution=execution,
            context={},
        )
        session.add(row)
        await session.commit()
        return row.session_id


async def test_a_plugin_runs_completion_entry_wakes_its_workflow(sessions) -> None:
    """R8: the recorded completion of `ge-plugin-run-8kjlc` sets its analysis's look
    and wakes `PluginRunWorkflow` once; another run's row is left alone."""
    run = await _plugin_run(sessions, OK_EXECUTION)
    other = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/ge-plugin-run-zzzzz")
    sub, wake = FakeSubscription(), Waker()
    entry = _run_fixture("cloudrun-ge-plugin-run-ok.json")

    await _consumer(sessions, wake).handle(RUN_EVENTS, sub, [entry, entry])

    assert await _look(sessions, Analysis, Analysis.analysis_id, run)
    assert await _look(sessions, Analysis, Analysis.analysis_id, other) is None
    assert wake.calls == [(PLUGIN_RUNS, [run])]
    assert sub.acked == ["ack-run", "ack-run"]


async def test_a_task_qa_completion_entry_wakes_its_generation(sessions) -> None:
    """R8 parity: the recorded failed execution is a Task QA session's
    (`GE_PLUGIN_SESSION_ORDER`); the same entry shape wakes `TaskQaWorkflow`."""
    session_id = await _qa_session(sessions, SESSION_EXECUTION)
    finished = await _qa_session(sessions, SESSION_EXECUTION, status="idle")
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(
        RUN_EVENTS, sub, [_run_fixture("cloudrun-ge-plugin-run-fail.json")]
    )

    assert await _look(sessions, TaskQaSession, TaskQaSession.session_id, session_id)
    assert (
        await _look(sessions, TaskQaSession, TaskQaSession.session_id, finished)
    ) is None
    assert wake.calls == [(TASK_QA, [session_id])]


async def test_an_entry_of_another_cloud_run_job_matches_no_row(sessions) -> None:
    """The recorded `ge-taskqa-e2e-*` execution is another job's: acked, no row."""
    await _plugin_run(sessions, OK_EXECUTION)
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(
        RUN_EVENTS, sub, [_run_fixture("cloudrun-ge-taskqa-e2e-20261019-ok.json")]
    )

    assert wake.calls == [] and sub.acked == ["ack-run"]


# -- the reconcile backstop --------------------------------------------------------


class FakeExecutions:
    """The plugin-run Cloud Run job's listing: the views by execution name."""

    def __init__(self, views: dict[str, ExecutionView]) -> None:
        """List *views*."""
        self.views = views
        self.asked: list[set[str]] = []

    async def executions(self, wanted) -> dict[str, ExecutionView]:  # noqa: ANN001
        """The listed views among *wanted*."""
        self.asked.append(set(wanted))
        return {n: v for n, v in self.views.items() if n in wanted}


RUN_SUBSCRIPTION = "projects/general-envs-poc-20260824/subscriptions/ge-run-events-prod"


def _service(sessions, jobs, subscription: str | None = RUN_SUBSCRIPTION) -> Any:  # noqa: ANN001
    """The real reconcile method over the test database, on a stack that reads
    *subscription* (prod's shape by default)."""
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = sessions
    from ge_worker.settings import WorkerSettings

    service._settings = WorkerSettings(
        _env_file=None,
        reconcile_interval_seconds=300,
        run_events_subscription=subscription,
        build_events_recovery_topic=None,
    )
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment=DEPLOYMENT))
    service.cloud_run_jobs = jobs
    return service


async def test_reconcile_fixture_ignores_recovery_topic_from_environment(monkeypatch):
    """A test reconcile cannot publish to an ambient recovery topic."""
    from ge_worker import runner_build_events

    monkeypatch.setenv(
        "GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC",
        "projects/sentinel-project/topics/ge-runner-build-recovery",
    )
    publish = AsyncMock()
    monkeypatch.setattr(runner_build_events, "publish_build_reconcile", publish)
    session = AsyncMock()
    context = AsyncMock()
    context.__aenter__.return_value = session
    service = _service(lambda: context, None)
    service._maybe_reconcile_remote_lanes = AsyncMock()
    service.mark_batch_looks = AsyncMock()
    service.mark_cloud_run_looks = AsyncMock()
    service.collect_refinements = AsyncMock()
    await service.reconcile_remote_lanes()
    publish.assert_awaited_once_with(None, service._services.settings)


def _view(name: str, state: ExecutionState, ended_ago: float | None) -> ExecutionView:
    """An execution that ended *ended_ago* seconds ago, or is still running."""
    at = None if ended_ago is None else datetime.now(UTC) - timedelta(seconds=ended_ago)
    return ExecutionView(name, state, completion_time=at)


async def test_the_reconcile_finds_an_execution_that_ended_with_no_event(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """R8: an execution that ended before the previous pass, on a row with no look, gets
    one and is logged as missed; a just-ended one gets its look, silently."""
    late = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/late")
    recent = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/recent")
    running = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/running")
    qa = await _qa_session(sessions, f"{PLUGIN_JOB}/executions/qa-late")
    filed = await _plugin_run(
        sessions, f"{PLUGIN_JOB}/executions/filed", status=AnalysisStatus.FAILED
    )
    views = {
        f"{PLUGIN_JOB}/executions/{n}": _view(
            f"{PLUGIN_JOB}/executions/{n}", state, ago
        )
        for n, state, ago in [
            ("late", ExecutionState.SUCCEEDED, 900),
            ("recent", ExecutionState.FAILED, 30),
            ("running", ExecutionState.RUNNING, None),
            ("qa-late", ExecutionState.FAILED, 900),
            ("filed", ExecutionState.SUCCEEDED, 900),
        ]
    }
    jobs = FakeExecutions(views)

    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        due = await _service(sessions, jobs).mark_cloud_run_looks()

    assert sorted(due, key=str) == sorted([late, recent, qa], key=str)
    for row in (late, recent):
        assert await _look(sessions, Analysis, Analysis.analysis_id, row)
    assert await _look(sessions, Analysis, Analysis.analysis_id, running) is None
    assert await _look(sessions, Analysis, Analysis.analysis_id, filed) is None
    assert await _look(sessions, TaskQaSession, TaskQaSession.session_id, qa)
    messages = [r.getMessage() for r in caplog.records]
    missed = [m for m in messages if "event missed" in m]
    assert len(missed) == 2
    assert any(f"{PLUGIN_JOB}/executions/late ended" in m for m in missed)
    assert any(f"{PLUGIN_JOB}/executions/qa-late ended" in m for m in missed)
    assert len(jobs.asked) == 1 and len(jobs.asked[0]) == 4


async def test_a_cloud_run_end_past_event_delivery_logs_as_missed_within_one_pass(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """A lost entry is first seen by the pass after it, younger than the interval."""
    await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/lost")
    name = f"{PLUGIN_JOB}/executions/lost"
    jobs = FakeExecutions({name: _view(name, ExecutionState.SUCCEEDED, 180)})

    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        await _service(sessions, jobs).mark_cloud_run_looks()

    assert [r for r in caplog.records if "event missed" in r.getMessage()]


async def test_a_stack_reading_no_run_events_wakes_ended_rows_and_logs_no_miss(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """With no subscription no audit entry was expected, so a late end is no miss."""
    row = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/late")
    name = f"{PLUGIN_JOB}/executions/late"
    jobs = FakeExecutions({name: _view(name, ExecutionState.SUCCEEDED, 900)})

    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        due = await _service(sessions, jobs, subscription=None).mark_cloud_run_looks()

    assert due == [row]
    assert not [r for r in caplog.records if "event missed" in r.getMessage()]


async def test_a_pending_look_is_not_counted_as_a_missed_event(
    sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """The event arrived and set the look; the workflow has not looked yet."""
    row = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/late")
    async with sessions() as session:
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == row)
            .values(look_at=sa.func.now())
        )
        await session.commit()
    name = f"{PLUGIN_JOB}/executions/late"
    jobs = FakeExecutions({name: _view(name, ExecutionState.SUCCEEDED, 900)})

    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        assert await _service(sessions, jobs).mark_cloud_run_looks() == [row]

    assert not [r for r in caplog.records if "event missed" in r.getMessage()]


async def test_an_execution_the_listing_no_longer_has_gets_a_look(sessions) -> None:
    """The look makes the workflow's own poll resolve it (`the execution is gone`)."""
    row = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/vanished")
    assert await _service(sessions, FakeExecutions({})).mark_cloud_run_looks() == [row]
    assert await _look(sessions, Analysis, Analysis.analysis_id, row)


async def test_with_no_plugin_job_configured_the_reconcile_does_nothing(
    sessions,
) -> None:
    """A stack without the plugin-run job lists nothing and marks nothing."""
    await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/late")
    assert await _service(sessions, None).mark_cloud_run_looks() == []


# -- the dispatcher's wake pass serves every table -----------------------------------


def _activities(sessions, client) -> Any:  # noqa: ANN001
    """`JobActivities` over the test database and a recording Temporal client."""
    from ge_worker.activities import JobActivities

    service = SimpleNamespace(sessionmaker=sessions, deployment=DEPLOYMENT)
    return JobActivities(service, client, None, host_queue=None)  # type: ignore[arg-type]


async def _set_look(sessions, model, key, value, at) -> None:  # noqa: ANN001
    """Set a row's `look_at` as another writer would."""
    async with sessions() as session:
        await session.execute(sa.update(model).where(key == value).values(look_at=at))
        await session.commit()


async def test_the_due_pass_wakes_plugin_runs_and_task_qa_sessions_and_clears_them(
    sessions,
) -> None:
    """R2, R8: a due look wakes `plugin-run/<id>` or `task-qa/<id>/<generation>` and is
    cleared."""
    from test_look_at import _Client

    past = datetime.now(UTC) - timedelta(seconds=1)
    run = await _plugin_run(sessions, OK_EXECUTION)
    qa = await _qa_session(sessions, SESSION_EXECUTION)
    await _set_look(sessions, Analysis, Analysis.analysis_id, run, past)
    await _set_look(sessions, TaskQaSession, TaskQaSession.session_id, qa, past)
    client = _Client()

    await _activities(sessions, client).wake_due()

    assert sorted(client.signals) == sorted([f"plugin-run/{run}", f"task-qa/{qa}/2"])
    assert await _look(sessions, Analysis, Analysis.analysis_id, run) is None
    assert await _look(sessions, TaskQaSession, TaskQaSession.session_id, qa) is None


async def test_an_api_cancel_a_revocation_and_a_failed_source_wake_their_workflows(
    sessions,
) -> None:
    """R8: writers outside the worker move `status`; the trigger sets the look and the
    pass wakes the run, the Task QA generation, and a comparison whose source failed."""
    from test_look_at import _Client

    from ge_api.db.tables import AnalysisSource

    cancelled = await _plugin_run(sessions, OK_EXECUTION)
    source = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/source")
    comparison = await _plugin_run(sessions, f"{PLUGIN_JOB}/executions/comparison")
    qa = await _qa_session(sessions, SESSION_EXECUTION)
    async with sessions() as session, session.begin():
        session.add(AnalysisSource(analysis_id=comparison, source_analysis_id=source))
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id.in_([cancelled, source]))
            .values(status=AnalysisStatus.CANCELLED)
        )
        await session.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == qa)
            .values(status="idle")
        )
    client = _Client()

    await _activities(sessions, client).wake_due()

    assert sorted(client.signals) == sorted(
        [
            f"plugin-run/{cancelled}",
            f"plugin-run/{source}",
            f"plugin-run/{comparison}",
            f"task-qa/{qa}/2",
        ]
    )


async def test_a_comparisons_deadline_look_sets_the_dispatchers_next_wake(
    sessions,
) -> None:
    """R3, R8: a look in the future wakes nothing now and bounds the dispatcher's
    sleep, as a job's due time does; an analysis's wake needs no owner column."""
    from test_look_at import _Client

    run = await _plugin_run(sessions, OK_EXECUTION)
    await _set_look(
        sessions,
        Analysis,
        Analysis.analysis_id,
        run,
        datetime.now(UTC) + timedelta(seconds=40),
    )
    client = _Client()

    wait = await _activities(sessions, client).wake_due()

    assert client.signals == []
    assert wait is not None and 30 < wait <= 40


async def test_wake_by_key_signals_one_workflow_of_the_table(sessions) -> None:
    """The consumer's wake path: the rows it just marked, in their own table."""
    from test_look_at import _Client

    run = await _plugin_run(sessions, OK_EXECUTION)
    await _set_look(sessions, Analysis, Analysis.analysis_id, run, datetime.now(UTC))
    client = _Client()

    woken = await _activities(sessions, client).wake([run], PLUGIN_RUNS)

    assert woken == 1 and client.signals == [f"plugin-run/{run}"]
    assert await _look(sessions, Analysis, Analysis.analysis_id, run) is None


async def test_a_worker_with_no_subscription_builds_no_consumer() -> None:
    """R12: a stack that names no subscription (an empty value counts) reads nothing and
    its jobs still finish through the reconcile."""
    from ge_worker.batch_events import build_event_consumer
    from ge_worker.settings import WorkerSettings

    worker = WorkerSettings(
        batch_events_subscription="",
        run_events_subscription=None,
        relay_events_subscription="",
        gateway_calls_subscription="",
    )
    assert worker.batch_events_subscription is None
    assert worker.relay_events_subscription is None
    assert worker.gateway_calls_subscription is None
    assert await build_event_consumer(worker, SimpleNamespace(), None, Waker()) is None  # type: ignore[arg-type]


async def test_the_reconcile_collects_each_refinement_finish_left_behind(
    sessions, monkeypatch
) -> None:
    """One batch across all rows, scoped to this stack's deployment."""
    from uuid import uuid4

    from ge_worker import service as module

    ids = [uuid4(), uuid4()]
    listed = AsyncMock(return_value=ids)
    collect = AsyncMock(return_value=True)
    monkeypatch.setattr(module, "uncollected_refinements", listed)
    monkeypatch.setattr(module, "collect_finished", collect)
    service = _service(sessions, FakeExecutions({}))
    service._services.storage = object()

    await service.collect_refinements()

    assert listed.await_args.args[1] == DEPLOYMENT
    assert [call.args[2] for call in collect.await_args_list] == ids


async def test_one_refinement_failing_leaves_the_rest_of_the_batch_to_run(
    sessions, monkeypatch
) -> None:
    """A row that raises must not hold back the rows listed after it on every pass."""
    from uuid import uuid4

    from ge_worker import service as module

    ids = [uuid4(), uuid4()]
    listed = AsyncMock(return_value=ids)
    collect = AsyncMock(side_effect=[RuntimeError("bad packet"), True])
    monkeypatch.setattr(module, "uncollected_refinements", listed)
    monkeypatch.setattr(module, "collect_finished", collect)
    service = _service(sessions, FakeExecutions({}))
    service._services.storage = object()

    await service.collect_refinements()

    assert [call.args[2] for call in collect.await_args_list] == ids


async def test_a_failed_collection_pass_never_stops_the_tick(
    sessions, monkeypatch
) -> None:
    """The pass runs after the other two, and its failure waits for the next tick."""
    service = _service(sessions, FakeExecutions({}))
    service._maybe_reconcile_remote_lanes = AsyncMock()
    service.mark_batch_looks = AsyncMock(return_value=[])
    service.mark_cloud_run_looks = AsyncMock(return_value=[])
    service.collect_refinements = AsyncMock(side_effect=RuntimeError("storage down"))

    await service.reconcile_remote_lanes()

    service.collect_refinements.assert_awaited_once()


# -- message to subject: live-relay object writes ------------------------------------


def _recorded_notice() -> dict[str, Any]:
    """The one GCS notice recorded from a scratch bucket (JSON_API_V1 OBJECT_FINALIZE),
    as `gcloud pubsub subscriptions pull --format json` printed it."""
    return json.loads((DATA / "relay_events" / "relay-notice.json").read_text())[0][
        "message"
    ]


def _notice(object_name: str | None = None, *, ack_id: str = "ack-relay") -> Received:
    """The recorded notice as the client library hands it over (raw `data` bytes); with
    *object_name* only the fields that carry the object's name are rewritten."""
    message = _recorded_notice()
    attributes = dict(message["attributes"])
    data = base64.urlsafe_b64decode(message["data"])
    if object_name is None:
        return Received(ack_id, attributes, data)
    old, resource = attributes["objectId"], json.loads(data)
    attributes["objectId"] = object_name
    resource["name"] = object_name
    resource["id"] = resource["id"].replace(old, object_name)
    for link in ("selfLink", "mediaLink"):
        resource[link] = resource[link].replace(
            quote(old, safe=""), quote(object_name, safe="")
        )
    return Received(ack_id, attributes, json.dumps(resource).encode())


async def _writer_names(root: Path, job_id: UUID, trial: str) -> dict[str, str]:
    """The object names `LiveRelayPush` really writes for one trial, by kind: two
    batches and a meta from a first VM, then a retried VM's boundary and pointer."""
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.live_relay import LiveRelayPush, live_prefix
    from ge_core.live_trajectory import (
        LiveStepBatch,
        LiveStreamMeta,
        LiveStreamState,
        LiveTailCursor,
        LiveTier,
        append_step_batch,
        make_stream_ref,
        write_meta,
    )

    store = LocalNamedObjectStore(root / "bucket")
    for vm, steps in (("vm1", (1, 2)), ("vm2", (1,))):
        out = root / vm / "jobs" / str(job_id)
        (out / trial / "agent").mkdir(parents=True)
        ref = make_stream_ref(job_id, trial)
        for step in steps:
            cursor = LiveTailCursor(
                source="agent/a.txt",
                device=1,
                inode=2,
                offset=step * 100,
                checkpoint_sha256=f"sha256:{'a' * 64}",
                event_count=step,
            )
            append_step_batch(
                out / trial,
                LiveStepBatch(
                    stream_ref=ref,
                    cursor=cursor,
                    steps=[{"step_id": step, "source": "agent", "message": "m"}],
                    last_step_id=step,
                ),
            )
        write_meta(
            out / trial,
            LiveStreamMeta(
                stream_ref=ref,
                trial_name=trial,
                agent_name="claude-code",
                state=LiveStreamState.RUNNING,
                last_step_id=steps[-1],
                live_tier=LiveTier.INCREMENTAL,
            ),
        )
        await LiveRelayPush(store, job_id=job_id, phase="agent").sync(out)
    names = [n async for n in store.names(live_prefix(job_id, "agent"))]
    kinds = {
        "batch": next(n for n in names if n.endswith("/batches/00000001.jsonl")),
        "boundary": next(n for n in names if n.endswith(".restart.jsonl")),
        "meta": next(n for n in names if n.endswith("/meta.json")),
        "pointer": next(n for n in names if n.endswith("/restart.json")),
        "index": next(n for n in names if n.endswith("/trials.json")),
    }
    return kinds


@pytest.fixture
async def queue_notices(isolated_engine: AsyncEngine):  # noqa: ANN201
    """Every payload committed on the private queue channel, as a replica hears it."""
    import asyncpg

    from ge_api.services.worker_wakes import QUEUE_CHANNEL

    received: asyncio.Queue[str] = asyncio.Queue()
    dsn = isolated_engine.url.set(drivername="postgresql").render_as_string(
        hide_password=False
    )
    connection = await asyncpg.connect(dsn)
    await connection.add_listener(
        QUEUE_CHANNEL, lambda _c, _pid, _channel, payload: received.put_nowait(payload)
    )
    try:
        yield received
    finally:
        await connection.close()


async def _arrived(received: asyncio.Queue[str], count: int) -> list[str]:
    """The next *count* notices, each awaited on the listener's own callback."""
    return [await asyncio.wait_for(received.get(), 5) for _ in range(count)]


async def test_a_relay_notice_announces_its_trial_and_acks_after_the_commit(
    sessions, queue_notices, tmp_path
) -> None:
    """Writer names -> one `live_relay:<job>:<trial>` notice per distinct trial in a
    pull of repeats, acked only once the commit holds; a failed announce sends nothing
    (rolled back) and nacks the whole pull."""
    from ge_core.live_relay import relay_subject

    job_id = uuid4()
    mine = await _writer_names(tmp_path / "a", job_id, "task__one")
    other = await _writer_names(tmp_path / "b", job_id, "task__two")
    pull = [
        _notice(mine["batch"], ack_id="1"),
        _notice(mine["batch"], ack_id="2"),  # a redelivery
        _notice(mine["meta"], ack_id="3"),
        _notice(mine["boundary"], ack_id="4"),
        _notice(mine["pointer"], ack_id="5"),
        _notice(other["meta"], ack_id="6"),
        _notice(mine["index"], ack_id="7"),  # job-level: not a trial's object
    ]
    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(RELAY_EVENTS, subscription)]
    )

    await consumer.handle(RELAY_EVENTS, subscription, pull)

    assert sorted(await _arrived(queue_notices, 2)) == sorted(
        [relay_subject(job_id, "task__one"), relay_subject(job_id, "task__two")]
    )
    assert queue_notices.empty()
    assert sorted(subscription.acked) == [str(i) for i in range(1, 8)]
    assert subscription.nacked == []

    # A failure after the first announce rolls the commit back: the whole pull goes back
    # to the subscription, and the next commit's notice is the first one to arrive.
    calls: list[tuple[UUID, str]] = []

    def explode_on_second(name: tuple[UUID, str]) -> str:
        """Announce the first name, then fail."""
        calls.append(name)
        if len(calls) == 2:
            raise RuntimeError("announce failed")
        return RELAY_EVENTS.announce(name)  # type: ignore[misc]

    failing = dataclasses.replace(RELAY_EVENTS, announce=explode_on_second)
    again = FakeSubscription()
    with pytest.raises(RuntimeError, match="announce failed"):
        await consumer.handle(failing, again, pull)
    assert again.acked == [] and sorted(again.nacked) == [str(i) for i in range(1, 8)]
    barrier = f"jobs/{job_id}/agent/live/task__three/meta.json"
    await consumer.handle(RELAY_EVENTS, subscription, [_notice(barrier)])
    assert await _arrived(queue_notices, 1) == [relay_subject(job_id, "task__three")]
    assert queue_notices.empty()


async def test_a_batch_of_non_relay_paths_opens_no_session_and_logs_nothing(
    caplog, monkeypatch
) -> None:
    """The recorded notice is a real `jobs/` object that is not a relay name; with the
    job-level and phase files it is dropped before any database work: no session, no
    JSON decode of `data`, no log line, and one ack for the whole pull."""
    job_id = uuid4()
    prefix = f"jobs/{job_id}/agent"
    pull = [_notice(ack_id="recorded")] + [
        _notice(name, ack_id=name)
        for name in (
            f"{prefix}/live/trials.json",
            f"{prefix}/live/harbor.log.tail",
            f"{prefix}/manifest.json",
            f"jobs/{job_id}/grader/done.json",
        )
    ]

    def no_session() -> None:
        """A database touch is a failure of this test."""
        raise AssertionError("a non-relay notice opened a database session")

    def no_decode(*_args: Any, **_kwargs: Any) -> None:
        """Dropping a notice never decodes its `data`."""
        raise AssertionError("a non-relay notice decoded its data")

    subscription = FakeSubscription()
    consumer = EventConsumer(
        no_session,  # type: ignore[arg-type]
        DEPLOYMENT,
        Waker(),
        [(RELAY_EVENTS, subscription)],
    )
    monkeypatch.setattr("ge_worker.batch_events.json.loads", no_decode)
    with caplog.at_level(logging.DEBUG, logger="ge_worker.batch_events"):
        await consumer.handle(RELAY_EVENTS, subscription, pull)

    assert sorted(subscription.acked) == sorted(m.ack_id for m in pull)
    assert subscription.nacked == []
    assert [r for r in caplog.records if r.name == "ge_worker.batch_events"] == []


def test_the_recorded_notice_carries_the_attributes_the_parse_reads() -> None:
    """If Google's notice format drops `objectId` this fails, not production: the
    recorded notice has it, the route reads only it, and the recorded name is not a
    relay name while a name the writer produces is."""
    from ge_worker.batch_events import relay_object_name

    recorded = _notice()
    assert {"objectId", "eventType", "bucketId", "objectGeneration"} <= set(
        recorded.attributes
    )
    assert recorded.attributes["eventType"] == "OBJECT_FINALIZE"
    assert relay_object_name(recorded) is None
    job_id = uuid4()
    name = f"jobs/{job_id}/agent/live/task__trial/batches/00000001.jsonl"
    assert relay_object_name(_notice(name)) == (job_id, "task__trial")
    assert relay_object_name(Received("x", {}, b"")) is None


def _call_record_notice(*, ack_id: str = "ack-call", **fields: str | None) -> Received:
    """A real call record's notice (logbook Step 22) as the client library hands it
    over; *fields* replace its object metadata, None removing one."""
    message = json.loads(
        (DATA / "gateway_calls" / "call-record-notice.json").read_text()
    )[0]["message"]
    data = base64.urlsafe_b64decode(message["data"])
    if fields:
        resource = json.loads(data)
        merged = {**resource["metadata"], **fields}
        resource["metadata"] = {k: v for k, v in merged.items() if v is not None}
        data = json.dumps(resource).encode()
    return Received(ack_id, dict(message["attributes"]), data)


async def test_a_call_record_notice_adds_its_index_row_once(sessions) -> None:
    """The row is built from the notice's object metadata alone, the object is never
    read, a redelivery adds nothing, and the pull is acked after the commit."""
    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )
    notice = _call_record_notice()

    await consumer.handle(
        GATEWAY_CALL_EVENTS,
        subscription,
        [notice, dataclasses.replace(notice, ack_id="again")],
    )
    await consumer.handle(
        GATEWAY_CALL_EVENTS,
        subscription,
        [dataclasses.replace(notice, ack_id="later")],
    )

    async with sessions() as session:
        rows = (await session.scalars(sa.select(GatewayCallRecord))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.object_name == notice.attributes["objectId"]
    assert (row.user_id, row.key_kind, row.saved_key, row.status) == (
        "live-check",
        "se",
        "anthro_4_2",
        "success",
    )
    assert (row.session, row.agent, row.model, row.provider) == (
        "probe-session-1",
        "probe-agent-1",
        "claude-haiku-5-5",
        "anthropic",
    )
    assert (row.prompt_tokens, row.completion_tokens, row.duration_ms) == (367, 4, 814)
    assert row.size_bytes == 988
    assert row.cost_usd == Decimal("3.87e-05")
    assert row.started_at == datetime(2026, 11, 11, 2, 22, 19, 644738, tzinfo=UTC)
    assert subscription.acked == ["ack-call", "again", "later"]
    assert subscription.nacked == []


@pytest.mark.parametrize(
    "notice",
    [
        _call_record_notice(user_id=None),
        _call_record_notice(status=None),
        dataclasses.replace(
            _call_record_notice(),
            attributes={
                **_call_record_notice().attributes,
                "objectId": "elsewhere/x.json.gz",
            },
        ),
    ],
    ids=["no owner", "no status", "outside users/"],
)
async def test_a_notice_that_names_no_record_is_acked_without_a_row(
    sessions, notice: Received
) -> None:
    """Nothing here can be indexed, so it is dropped rather than retried forever."""
    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )

    await consumer.handle(GATEWAY_CALL_EVENTS, subscription, [notice])

    async with sessions() as session:
        assert (await session.scalars(sa.select(GatewayCallRecord))).all() == []
    assert subscription.acked == [notice.ack_id]


def test_an_unparseable_number_in_metadata_is_left_empty() -> None:
    """A field that does not parse stays empty instead of failing the whole pull."""
    notice = call_record_notice(
        _call_record_notice(
            prompt_tokens="many",
            cache_read_tokens="--5",
            cache_write_tokens="nope",
            cost_usd="cheap",
            started_at="soon",
            first_token_at="later",
            ended_at="never",
        )
    )

    assert notice is not None
    row = _call_record_row(notice)
    assert (
        row["prompt_tokens"],
        row["cache_read_tokens"],
        row["cache_write_tokens"],
        row["cost_usd"],
        row["started_at"],
        row["first_token_at"],
        row["ended_at"],
    ) == (None, None, None, None, None, None, None)
    assert row["completion_tokens"] == 4


async def test_a_call_record_notice_persists_trace_fields_and_accepts_legacy_notices(
    sessions,
) -> None:
    """New SE-key, trace, timing, cache and error metadata persist once; a pre-rollout
    notice lacking those keys still commits cleanly with nulls."""
    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    enriched = _call_record_notice(
        ack_id="ack-enriched",
        se_key_prefix="fdf8c44318fa",
        trace_id="a2c274e2-72ef-4abf-9477-b05367d5337c",
        traceparent=traceparent,
        first_token_at="2026-11-11T02:22:20.001000Z",
        ended_at="2026-11-11T02:22:20.459187Z",
        cache_read_tokens="128",
        cache_write_tokens="64",
        error_code="499",
    )
    legacy = dataclasses.replace(
        _call_record_notice(ack_id="ack-legacy"),
        attributes={
            **_call_record_notice().attributes,
            "objectId": "users/live-check/sessions/legacy/20261111T022219Z-old.json.gz",
        },
    )

    await consumer.handle(
        GATEWAY_CALL_EVENTS,
        subscription,
        [enriched, dataclasses.replace(enriched, ack_id="ack-dup"), legacy],
    )

    async with sessions() as session:
        rows = {
            r.object_name: r
            for r in (await session.scalars(sa.select(GatewayCallRecord))).all()
        }
    assert len(rows) == 2
    got = rows[enriched.attributes["objectId"]]
    assert (got.se_key_prefix, got.trace_id, got.traceparent, got.error_code) == (
        "fdf8c44318fa",
        "a2c274e2-72ef-4abf-9477-b05367d5337c",
        traceparent,
        "499",
    )
    assert (got.cache_read_tokens, got.cache_write_tokens) == (128, 64)
    assert got.first_token_at == datetime(2026, 11, 11, 2, 22, 20, 1000, tzinfo=UTC)
    assert got.ended_at == datetime(2026, 11, 11, 2, 22, 20, 459187, tzinfo=UTC)
    old = rows[legacy.attributes["objectId"]]
    assert (
        old.se_key_prefix,
        old.trace_id,
        old.traceparent,
        old.error_code,
        old.first_token_at,
        old.ended_at,
        old.cache_read_tokens,
        old.cache_write_tokens,
    ) == (None, None, None, None, None, None, None, None)
    assert subscription.acked == ["ack-enriched", "ack-dup", "ack-legacy"]
    assert subscription.nacked == []


async def test_store_call_records_confirms_unminted_se_keys_once_per_batch(
    sessions,
) -> None:
    """One batch UPDATE confirms unminted SE keys from call records; a second batch
    for a confirmed key updates zero rows and leaves xmin untouched."""
    t_early = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
    t_later = datetime(2026, 11, 18, 11, 0, tzinfo=UTC)
    t_second = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    async with sessions() as session:
        session.add(User(user_id="live-check", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add_all(
            [
                ApiKey(
                    prefix="aaaaaaaaaaaa",
                    user_id="live-check",
                    salt="s1",
                    key_hash="h1",
                ),
                ApiKey(
                    prefix="bbbbbbbbbbbb",
                    user_id="live-check",
                    salt="s2",
                    key_hash="h2",
                ),
                ApiKey(
                    prefix="cccccccccccc",
                    user_id="live-check",
                    salt="s3",
                    key_hash="h3",
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                SeKeyAccess(
                    prefix="aaaaaaaaaaaa",
                    user_id="live-check",
                    gateway_id="https://gw.test",
                ),
                SeKeyAccess(
                    prefix="bbbbbbbbbbbb",
                    user_id="live-check",
                    gateway_id="https://gw.test",
                ),
                SeKeyAccess(
                    prefix="cccccccccccc",
                    user_id="live-check",
                    gateway_id="https://gw.test",
                    released_at=t_early,
                ),
            ]
        )
        await session.commit()

    def _notice_for(ack_id: str, obj: str, **fields: str | None) -> Received:
        """Build a call-record notice with a unique objectId and overridden metadata."""
        base = _call_record_notice(ack_id=ack_id, **fields)
        return dataclasses.replace(
            base, attributes={**base.attributes, "objectId": obj}
        )

    executed: list[tuple[str, int]] = []

    def _record_sql(_conn, cursor, statement, _params, _ctx, _many) -> None:
        """Capture each executed SQL statement and affected row count."""
        executed.append((statement, cursor.rowcount))

    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )
    sync_engine = sessions.kw["bind"].sync_engine
    event.listen(sync_engine, "after_cursor_execute", _record_sql)
    try:
        batch1 = [
            _notice_for(
                "ack-a2",
                "users/live-check/sessions/s/a2.json.gz",
                se_key_prefix="aaaaaaaaaaaa",
                started_at=t_later.isoformat().replace("+00:00", "Z"),
            ),
            _notice_for(
                "ack-a1",
                "users/live-check/sessions/s/a1.json.gz",
                se_key_prefix="aaaaaaaaaaaa",
                started_at=t_early.isoformat().replace("+00:00", "Z"),
            ),
            _notice_for(
                "ack-b1",
                "users/live-check/sessions/s/b1.json.gz",
                se_key_prefix="bbbbbbbbbbbb",
                started_at=t_later.isoformat().replace("+00:00", "Z"),
            ),
            _notice_for(
                "ack-c1",
                "users/live-check/sessions/s/c1.json.gz",
                se_key_prefix="cccccccccccc",
                started_at=t_early.isoformat().replace("+00:00", "Z"),
            ),
            _notice_for(
                "ack-job",
                "users/live-check/sessions/s/j1.json.gz",
                key_kind="job",
                se_key_prefix="aaaaaaaaaaaa",
                started_at=t_early.isoformat().replace("+00:00", "Z"),
            ),
        ]
        await consumer.handle(GATEWAY_CALL_EVENTS, subscription, batch1)
        batch1_sql = list(executed)
        executed.clear()
    finally:
        event.remove(sync_engine, "after_cursor_execute", _record_sql)

    table_sql_1 = [
        (sql, rc)
        for sql, rc in batch1_sql
        if "gateway_call_records" in sql or "se_key_access" in sql
    ]
    assert not any(sql.lstrip().upper().startswith("SELECT") for sql, _ in table_sql_1)
    se_updates_1 = [(sql, rc) for sql, rc in table_sql_1 if "se_key_access" in sql]
    assert len(table_sql_1) == 2
    assert len(se_updates_1) == 1
    assert se_updates_1[0][1] == 2

    async with sessions() as session:
        rows = {
            r.prefix: r.minted_at
            for r in (await session.scalars(sa.select(SeKeyAccess))).all()
        }
        xmin_before = await session.scalar(
            sa.text(
                "SELECT xmin::text FROM se_key_access WHERE prefix = 'aaaaaaaaaaaa'"
            )
        )
        listed = await list_own_keys_with_gateway_access(session, "live-check")
    assert rows == {
        "aaaaaaaaaaaa": t_early,
        "bbbbbbbbbbbb": t_later,
        "cccccccccccc": None,
    }
    assert {key.prefix: reaches for key, reaches in listed} == {
        "aaaaaaaaaaaa": True,
        "bbbbbbbbbbbb": True,
        "cccccccccccc": False,
    }

    event.listen(sync_engine, "after_cursor_execute", _record_sql)
    try:
        batch2 = [
            _notice_for(
                "ack-a3",
                "users/live-check/sessions/s/a3.json.gz",
                se_key_prefix="aaaaaaaaaaaa",
                started_at=t_second.isoformat().replace("+00:00", "Z"),
            ),
        ]
        await consumer.handle(GATEWAY_CALL_EVENTS, subscription, batch2)
        batch2_sql = list(executed)
        executed.clear()

        batch3 = [
            _notice_for(
                "ack-j2",
                "users/live-check/sessions/s/j2.json.gz",
                key_kind="job",
                se_key_prefix=None,
                started_at=t_second.isoformat().replace("+00:00", "Z"),
            ),
        ]
        await consumer.handle(GATEWAY_CALL_EVENTS, subscription, batch3)
        batch3_sql = list(executed)
    finally:
        event.remove(sync_engine, "after_cursor_execute", _record_sql)

    table_sql_2 = [
        (sql, rc)
        for sql, rc in batch2_sql
        if "gateway_call_records" in sql or "se_key_access" in sql
    ]
    assert not any(sql.lstrip().upper().startswith("SELECT") for sql, _ in table_sql_2)
    se_updates_2 = [(sql, rc) for sql, rc in table_sql_2 if "se_key_access" in sql]
    assert all(rc == 0 for _, rc in se_updates_2)
    assert not any("se_key_access" in sql for sql, _ in batch3_sql)

    async with sessions() as session:
        row_a = await session.get(SeKeyAccess, "aaaaaaaaaaaa")
        xmin_after = await session.scalar(
            sa.text(
                "SELECT xmin::text FROM se_key_access WHERE prefix = 'aaaaaaaaaaaa'"
            )
        )
    assert row_a is not None and row_a.minted_at == t_early
    assert xmin_after == xmin_before


@pytest.mark.parametrize(
    "started_at", [None, "not-a-timestamp"], ids=["missing", "unparseable"]
)
async def test_store_call_records_uses_clock_fallback_without_valid_started_at(
    sessions, monkeypatch: pytest.MonkeyPatch, started_at: str | None
) -> None:
    """An SE call notice with missing or unparseable started_at stamps minted_at from
    the worker clock."""
    import ge_worker.batch_events as batch_events_mod

    fixed_now = datetime(2026, 11, 20, 9, 15, 0, tzinfo=UTC)

    class _FixedDateTime(datetime):
        """Datetime subclass pinned to *fixed_now* for `now()` calls."""

        @classmethod
        def now(cls, tz=None):
            """Return the controlled confirmation timestamp."""
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(batch_events_mod, "datetime", _FixedDateTime)
    prefix = "1234567890ab" if started_at is None else "1234567890cd"
    async with sessions() as session:
        session.add(User(user_id="live-check", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            ApiKey(
                prefix=prefix,
                user_id="live-check",
                salt="s-fb",
                key_hash="h-fb",
            )
        )
        await session.flush()
        session.add(
            SeKeyAccess(
                prefix=prefix,
                user_id="live-check",
                gateway_id="https://gw.test",
                minted_at=None,
            )
        )
        await session.commit()

    notice = dataclasses.replace(
        _call_record_notice(
            ack_id=f"ack-{prefix}", se_key_prefix=prefix, started_at=started_at
        ),
        attributes={
            **_call_record_notice(
                ack_id=f"ack-{prefix}", se_key_prefix=prefix, started_at=started_at
            ).attributes,
            "objectId": f"users/live-check/sessions/s/{prefix}.json.gz",
        },
    )
    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )
    await consumer.handle(GATEWAY_CALL_EVENTS, subscription, [notice])

    async with sessions() as session:
        row = await session.get(SeKeyAccess, prefix)
    assert row is not None and row.minted_at == fixed_now


async def test_store_call_records_confirms_a_key_only_from_its_owners_call(
    sessions,
) -> None:
    """A call record naming another user's SE key leaves that key unconfirmed, while
    the owner's own call in the same batch confirms theirs."""
    started = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    async with sessions() as session:
        session.add(User(user_id="live-check", role=Role.CONTRIBUTOR))
        await session.flush()
        for prefix in ("dddddddddddd", "eeeeeeeeeeee"):
            session.add(
                ApiKey(prefix=prefix, user_id="live-check", salt="s", key_hash="h")
            )
        await session.flush()
        for prefix in ("dddddddddddd", "eeeeeeeeeeee"):
            session.add(
                SeKeyAccess(
                    prefix=prefix, user_id="live-check", gateway_id="https://gw.test"
                )
            )
        await session.commit()

    def _notice(prefix: str, user_id: str) -> Received:
        """A call notice recorded for *user_id* that names SE key *prefix*."""
        base = _call_record_notice(
            ack_id=f"ack-{prefix}",
            se_key_prefix=prefix,
            user_id=user_id,
            started_at=started.isoformat().replace("+00:00", "Z"),
        )
        name = f"users/{user_id}/sessions/s/{prefix}.json.gz"
        return dataclasses.replace(
            base, attributes={**base.attributes, "objectId": name}
        )

    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions, DEPLOYMENT, Waker(), [(GATEWAY_CALL_EVENTS, subscription)]
    )
    await consumer.handle(
        GATEWAY_CALL_EVENTS,
        subscription,
        [
            _notice("dddddddddddd", "someone-else"),
            _notice("eeeeeeeeeeee", "live-check"),
        ],
    )

    async with sessions() as session:
        rows = {
            r.prefix: r.minted_at
            for r in (await session.scalars(sa.select(SeKeyAccess))).all()
        }
    assert rows == {"dddddddddddd": None, "eeeeeeeeeeee": started}


PLUGIN_BATCH_JOB = (
    "projects/453345977606/locations/us-east1/jobs/ge-plugin-batch-" + "a" * 32
)


def _plugin_batch_fixture(name: str) -> list[Received]:
    """U1's recorded `ok`-job state messages with `JobName` set to *name*."""
    return [
        dataclasses.replace(m, attributes={**m.attributes, "JobName": name})
        for m in _batch_fixture()
    ]


def test_a_plugin_batch_notice_names_its_full_job_and_a_trials_names_none() -> None:
    """Only a Batch plugin job's notice names a run; a trial's or bare id names none."""
    (first, *_) = _plugin_batch_fixture(PLUGIN_BATCH_JOB)
    assert plugin_batch_job(first) == PLUGIN_BATCH_JOB
    trial = (
        f"projects/1/locations/us-east1/jobs/{batch_job_id(uuid4(), BatchPhase.AGENT)}"
    )
    assert plugin_batch_job(Received("a", {"JobName": trial}, b"")) is None
    assert (
        plugin_batch_job(Received("a", {"JobName": "ge-plugin-batch-abc"}, b"")) is None
    )
    assert plugin_batch_job(Received("a", {}, b"")) is None
    # The Cloud Run job is `ge-plugin-run`; its name must never read as a Batch run.
    run_job = "projects/1/locations/us-east1/jobs/ge-plugin-run"
    assert plugin_batch_job(Received("a", {"JobName": run_job}, b"")) is None


async def test_a_plugin_batch_notice_wakes_its_run_once(sessions) -> None:
    """The run recorded under a Batch job's name gets one look and one wake, as a
    Cloud Run completion does; another run's row is left alone."""
    run = await _plugin_run(sessions, PLUGIN_BATCH_JOB)
    other = await _plugin_run(sessions, PLUGIN_BATCH_JOB.replace("a" * 32, "b" * 32))
    sub, wake = FakeSubscription(), Waker()

    await _consumer(sessions, wake).handle(
        PLUGIN_BATCH_EVENTS, sub, _plugin_batch_fixture(PLUGIN_BATCH_JOB)
    )

    assert await _look(sessions, Analysis, Analysis.analysis_id, run)
    assert await _look(sessions, Analysis, Analysis.analysis_id, other) is None
    assert wake.calls == [(PLUGIN_RUNS, [run])]
