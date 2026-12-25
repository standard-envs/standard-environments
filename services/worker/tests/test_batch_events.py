"""The event consumer: a Batch or Cloud Run message sets its row's look, is acked
after the commit, and wakes the workflow once. Fixtures are U1's recorded messages."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from google.api_core.exceptions import DeadlineExceeded
from google.pubsub_v1.types import PubsubMessage, PullResponse, ReceivedMessage
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    User,
)
from ge_core.adapters.cloud_run_jobs import ExecutionState, ExecutionView
from ge_core.gcp_batch.handle import batch_job_id
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.models.user import Role
from ge_core.ports.runner import RunStatus
from ge_worker.activities import PLUGIN_RUNS
from ge_worker.batch_events import (
    PLUGIN_BATCH_EVENTS,
    RELAY_EVENTS,
    EventConsumer,
    PubSubSubscription,
    Received,
    Route,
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


async def test_an_unexpected_parser_error_leaves_the_batch_unacked() -> None:
    """A parser bug is not a malformed payload: the batch is retried, not dropped."""
    route = SimpleNamespace(
        name="batch",
        skips_are_normal=False,
        parse=lambda message: (_ for _ in ()).throw(AttributeError("parser bug")),
    )
    subscription = FakeSubscription()
    consumer = EventConsumer(None, DEPLOYMENT, Waker(), [])
    with pytest.raises(AttributeError):
        await consumer.handle(route, subscription, [Received("ack-1", {}, b"{}")])
    assert subscription.acked == []
    assert subscription.nacked == []


async def test_a_malformed_payload_is_the_parsers_own_none_and_is_acked() -> None:
    """A parser turns a malformed payload into None; the consumer acks that message."""
    assert cloud_run_execution(Received("ack-1", {}, b"{not json")) is None
    route = SimpleNamespace(
        name="batch", skips_are_normal=False, parse=lambda message: None
    )
    subscription = FakeSubscription()
    consumer = EventConsumer(None, DEPLOYMENT, Waker(), [])
    await consumer.handle(route, subscription, [Received("ack-1", {}, b"{}")])
    assert subscription.acked == ["ack-1"]
    assert subscription.nacked == []


# -- the reconcile backstop --------------------------------------------------------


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


# -- the dispatcher's wake pass serves every table -----------------------------------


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
    resource = json.loads(data)
    _rename(attributes, resource, object_name)
    return Received(ack_id, attributes, json.dumps(resource).encode())


def _rename(attributes: dict, resource: dict, object_name: str) -> None:
    """Rewrite every field of a storage notice that carries its object's name."""
    old = attributes["objectId"]
    attributes["objectId"] = object_name
    resource["name"] = object_name
    resource["id"] = resource["id"].replace(old, object_name)
    for link in ("selfLink", "mediaLink"):
        resource[link] = resource[link].replace(
            quote(old, safe=""), quote(object_name, safe="")
        )


async def test_a_batch_of_non_relay_paths_opens_no_session_and_logs_nothing(
    caplog, monkeypatch
) -> None:
    """The recorded notice is a real `jobs/` object that is not a relay name; with the
    phase files it is dropped before any database work: no session, no
    JSON decode of `data`, no log line, and one ack for the whole pull."""
    job_id = uuid4()
    prefix = f"jobs/{job_id}/agent"
    pull = [_notice(ack_id="recorded")] + [
        _notice(name, ack_id=name)
        for name in (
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


async def test_each_live_write_is_announced_where_its_readers_listen() -> None:
    """A log line and a new trial wake the job's pages; a trial's batch wakes its open
    streams. Two writes of the log in one pull are one notice (START-SH-LIVELOG)."""
    job_id = uuid4()
    live = f"jobs/{job_id}/agent/live"
    names = ("harbor.log.tail", "harbor.log.tail", "trials.json")
    pull = [
        _notice(f"{live}/{name}", ack_id=str(n))
        for n, name in enumerate((*names, "task__trial/batches/00000001.jsonl"))
    ]
    session = AsyncMock()

    @asynccontextmanager
    async def sessions():
        """Hand the consumer the recording session."""
        yield session

    subscription = FakeSubscription()
    consumer = EventConsumer(
        sessions,  # type: ignore[arg-type]
        DEPLOYMENT,
        Waker(),
        [(RELAY_EVENTS, subscription)],
    )
    await consumer.handle(RELAY_EVENTS, subscription, pull)

    sent = sorted(
        tuple(call.args[0].compile(dialect=postgresql.dialect()).params.values())
        for call in session.execute.await_args_list
    )
    assert sent == [
        ("ge_live_changes", f"job:{job_id}"),
        ("ge_live_changes", f"job_log:{job_id}"),
        ("ge_worker_queues", f"live_relay:{job_id}:task__trial"),
    ]
    session.commit.assert_awaited_once()
    assert sorted(subscription.acked) == ["0", "1", "2", "3"]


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
    """A recorded call notice (logbook Step 22) with *fields* set in its metadata, None
    dropping one; given owner, session and call id it is named as `object_name` does."""
    message = json.loads(
        (DATA / "gateway_calls" / "call-record-notice.json").read_text()
    )[0]["message"]
    attributes = dict(message["attributes"])
    data = base64.urlsafe_b64decode(message["data"])
    if fields:
        resource = json.loads(data)
        merged = {**resource["metadata"], **fields}
        resource["metadata"] = meta = {k: v for k, v in merged.items() if v is not None}
        if {"user_id", "session", "call_id"} <= meta.keys():
            started = meta.get("started_at", "unknown")
            stamp = started.replace(":", "").replace("-", "")
            _rename(
                attributes,
                resource,
                f"users/{meta['user_id']}/sessions/{meta['session']}/"
                f"{stamp}-{meta['call_id']}.json.gz",
            )
        data = json.dumps(resource).encode()
    return Received(ack_id, attributes, data)


async def test_a_notice_with_an_unusable_size_keeps_its_row_with_no_size() -> None:
    """`²` is not decimal: keep the notice, store no size, ack the batch."""
    good = _call_record_notice(ack_id="good")
    resource = json.loads(good.data)
    resource["size"] = "²"
    bad = Received("bad", dict(good.attributes), json.dumps(resource).encode())
    notice = call_record_notice(bad)
    assert notice is not None and notice.size_bytes is None

    session = Mock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    store = AsyncMock()
    subscription = FakeSubscription()
    consumer = EventConsumer(lambda: session, DEPLOYMENT, Waker(), [])
    route = Route("gateway-calls", call_record_notice, (), store=store)
    await consumer.handle(route, subscription, [bad, good])
    store.assert_awaited_once()
    assert len(store.await_args.args[1]) == 2
    assert subscription.acked == ["bad", "good"]
    assert subscription.nacked == []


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


async def test_run_summaries_count_only_inserted_call_records(monkeypatch) -> None:
    """Only accepted notices contribute, and prepared rows carry their run marker."""
    from ge_api.db.tables.gateway_routes import GatewayCallRecord
    from ge_worker import batch_events, settings

    monkeypatch.setattr(
        settings,
        "get_worker_settings",
        lambda: SimpleNamespace(gateway_calls_retention_days=None),
    )
    notices = {
        call_record_notice(
            _call_record_notice(
                call_id=call_id, key_kind=kind, se_key_prefix="se-prefix"
            )
        )
        for call_id, kind in (("accepted", "se"), ("duplicate", "se"), ("job", "job"))
    }
    assert None not in notices
    accepted = [
        {
            **dict.fromkeys(GatewayCallRecord.__table__.c.keys()),
            "object_name": "accepted",
            "user_id": "owner",
            "call_id": "accepted",
            "status": "success",
            "key_kind": "se",
            "se_key_prefix": "se-prefix",
            "run_summary_id": "run-id",
        }
    ]
    result = Mock(mappings=lambda: Mock(all=lambda: accepted))
    session = Mock(execute=AsyncMock(return_value=result))
    changes, confirm = AsyncMock(), AsyncMock()
    marker = Mock(side_effect=lambda row: "run-id" if row["key_kind"] == "se" else None)
    monkeypatch.setattr(batch_events, "apply_call_changes", changes, raising=False)
    monkeypatch.setattr(batch_events, "run_summary_id", marker, raising=False)
    monkeypatch.setattr(batch_events, "confirm_se_keys", confirm)

    await batch_events.store_call_records(session, notices)

    statement = session.execute.await_args.args[0]
    # Only the fields apply_call_changes reads come back, not the whole row.
    assert {column.name for column in statement._returning} == {
        "user_id",
        "se_key_prefix",
        "run_summary_id",
        "session",
        "prompt_tokens",
        "completion_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "started_at",
        "ended_at",
    }
    changes.assert_awaited_once_with(session, [], accepted)
    confirmed = confirm.await_args.args[1]
    assert {row["call_id"] for row in confirmed} == {"accepted", "duplicate", "job"}
    assert {row["call_id"]: row["run_summary_id"] for row in confirmed} == {
        "accepted": "run-id",
        "duplicate": "run-id",
        "job": None,
    }


PLUGIN_BATCH_ID = "ge-plugin-batch-" + "a" * 32
#: Batch's notices name the project by number; the stored run names it by ID.
PLUGIN_BATCH_JOB = f"projects/453345977606/locations/us-east1/jobs/{PLUGIN_BATCH_ID}"
STORED_PLUGIN_BATCH_JOB = (
    f"projects/general-envs-poc-20260824/locations/us-east1/jobs/{PLUGIN_BATCH_ID}"
)


def _plugin_batch_fixture(name: str) -> list[Received]:
    """U1's recorded `ok`-job state messages with `JobName` set to *name*."""
    return [
        dataclasses.replace(m, attributes={**m.attributes, "JobName": name})
        for m in _batch_fixture()
    ]


def test_a_plugin_batch_notice_names_its_job_id_and_a_trials_names_none() -> None:
    """Only a Batch plugin job's notice names a run, by its job id; a trial's or bare id
    names none."""
    (first, *_) = _plugin_batch_fixture(PLUGIN_BATCH_JOB)
    assert plugin_batch_job(first) == PLUGIN_BATCH_ID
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


def _mocked_sessions(session: AsyncMock) -> Any:
    """A sessionmaker that yields the one mocked *session*."""

    @asynccontextmanager
    async def factory() -> Any:
        """Yield *session*."""
        yield session

    return factory


async def test_a_project_number_notice_wakes_the_run_stored_under_the_project_id() -> (
    None
):
    """The recorded notices name the project by number; the route's UPDATE keys on the
    job id, which the stored project-ID name ends in, and on nothing else."""
    analysis_id = uuid4()
    session = AsyncMock()
    session.scalars.return_value = [analysis_id]
    waker, subscription = Waker(), FakeSubscription()
    consumer = EventConsumer(_mocked_sessions(session), DEPLOYMENT, waker, [])
    trial = (
        f"projects/453345977606/locations/us-east1/jobs/"
        f"{batch_job_id(uuid4(), BatchPhase.AGENT)}"
    )
    other = PLUGIN_BATCH_JOB.replace("a" * 32, "b" * 32)
    pull = _plugin_batch_fixture(PLUGIN_BATCH_JOB) + [
        Received("trial", {"JobName": trial}, b""),
        Received("other", {"JobName": other}, b""),
    ]

    await consumer.handle(PLUGIN_BATCH_EVENTS, subscription, pull)

    (update,) = session.scalars.await_args_list
    sql = " ".join(
        str(
            update.args[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    match = "split_part(analyses.execution, '/jobs/', 2) IN"
    assert match in sql
    keys = sorted(sql.split(match, 1)[1].split(")", 1)[0].strip(" (").split(", "))
    assert keys == [f"'{PLUGIN_BATCH_ID}'", f"'{other.rsplit('/jobs/', 1)[1]}'"]
    assert PLUGIN_BATCH_JOB not in sql and trial.rsplit("/", 1)[1] not in sql
    assert waker.calls == [(PLUGIN_RUNS, [analysis_id])]
    assert sorted(subscription.acked) == sorted(m.ack_id for m in pull)


PLUGIN_BATCH_SUBSCRIPTION = (
    "projects/general-envs-poc-20260824/subscriptions/ge-plugin-batch-events-prod"
)


async def _missed_runs(
    caplog: Any, *, run_events: str | None, plugin_batch_events: str | None
) -> list[str]:
    """The missed-event lines one reconcile logs over a Batch plugin run and a Cloud Run
    one, both ended ten minutes ago with no look."""
    from ge_worker.settings import WorkerSettings

    rows = MagicMock()
    rows.all.return_value = [
        ("batch-run", STORED_PLUGIN_BATCH_JOB, None),
        ("cloud-run", OK_EXECUTION, None),
    ]
    empty = MagicMock()
    empty.all.return_value = []
    session = AsyncMock()
    session.execute.side_effect = [rows, empty, empty, MagicMock()]
    jobs = AsyncMock()
    jobs.executions.return_value = {
        name: _view(name, ExecutionState.SUCCEEDED, 600)
        for name in (STORED_PLUGIN_BATCH_JOB, OK_EXECUTION)
    }
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = _mocked_sessions(session)
    service._settings = WorkerSettings(
        _env_file=None,
        run_events_subscription=run_events,
        plugin_batch_events_subscription=plugin_batch_events,
    )
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment=DEPLOYMENT))
    service.cloud_run_jobs = jobs
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        assert await service.mark_cloud_run_looks() == ["batch-run", "cloud-run"]
    return [r.getMessage() for r in caplog.records if "event missed" in r.message]


async def test_a_missed_batch_plugin_run_logs_as_batch_on_its_own_subscription(
    caplog,
) -> None:
    """A Batch-lane run's miss reads "batch" (the metric's source label) and counts only
    where its subscription is read; a Cloud Run execution's stays "cloud run"."""
    lines = await _missed_runs(
        caplog, run_events=None, plugin_batch_events=PLUGIN_BATCH_SUBSCRIPTION
    )
    assert len(lines) == 1
    assert lines[0].startswith(
        f"batch event missed: plugin run {STORED_PLUGIN_BATCH_JOB} ended at "
    )
    caplog.clear()
    lines = await _missed_runs(
        caplog, run_events=RUN_SUBSCRIPTION, plugin_batch_events=None
    )
    assert len(lines) == 1
    assert lines[0].startswith(f"cloud run event missed: {OK_EXECUTION} ended at ")
