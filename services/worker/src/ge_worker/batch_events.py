"""Pub/Sub consumer for Batch, Cloud Run, relay-bucket and call-record events: a job or
run event sets its row's `look_at` and wakes the workflow once; a relay-object notice
announces its trial to open streams or its job to pages; a call record's notice adds its
index row. A message only says "look" or names one object, so a repeat is cheap."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from google.api_core.exceptions import DeadlineExceeded
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    GatewayCallRecord,
    JobSubmission,
    TraceGroup,
    TraceGroupStatus,
)
from ge_api.db.tables.gateway_routes import GatewayCallDeletion
from ge_api.db.tables.identity import Identity
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.identity import tombstoned
from ge_api.services.worker_wakes import LIVE_CHANNEL, QUEUE_CHANNEL
from ge_cli_core.scrubber import scrub
from ge_core.adapters.batch_plugin_jobs import JOB_PREFIX as PLUGIN_JOB_PREFIX
from ge_core.adapters.cloud_run_jobs import CloudRunJobs
from ge_core.gcp_batch.handle import batch_job_id
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.live_relay import job_notice, relay_notice, relay_subject
from ge_core.ports.runner import RunStatus
from ge_worker.activities import (
    JOBS,
    PLUGIN_RUNS,
    TASK_QA,
    TRACE_CONVERSIONS,
    WakeTable,
)
from ge_worker.gateway_key_runs import (
    COUNTED_COLUMNS,
    apply_call_changes,
    run_summary_id,
)
from ge_worker.refinement_ends import RefinementEnds
from ge_worker.search_v2 import execution_subject

logger = logging.getLogger(__name__)

#: Pub/Sub's own ceiling for one pull request, not a limit of ours.
_PULL_MAX = 1000
#: A pull that finds nothing returns after this long, so a stop is noticed.
_PULL_SECONDS = 20.0
#: Seconds to wait after a failed pull or commit before the next try.
_RETRY_SECONDS = 5.0
#: A job row is live while it is pending or running.
_LIVE_JOB = (RunStatus.PENDING, RunStatus.RUNNING)
#: Skill2Env names its jobs `ge-s2e-<32 hex>-<phase>` (`gcp_runner._batch_name`).
_S2E_PREFIX = "ge-s2e-"


@dataclass(frozen=True)
class Received:
    """One pulled message: what to ack, its attributes and its payload."""

    ack_id: str
    attributes: dict[str, str]
    data: bytes


class Subscription(Protocol):
    """One pull subscription: pull a batch, then ack or nack what was handled."""

    async def pull(self) -> list[Received]:
        """The messages waiting, or none after a quiet spell."""
        ...

    async def ack(self, ack_ids: Sequence[str]) -> None:
        """Remove these messages for good."""
        ...

    async def nack(self, ack_ids: Sequence[str]) -> None:
        """Make these messages deliverable again at once."""
        ...


class PubSubSubscription:
    """A subscription of the async client: a long pull holds no thread of the pool
    every `to_thread` shares, and a stop cancels it at once."""

    def __init__(self, client: Any, path: str) -> None:
        """*client* is a `SubscriberAsyncClient`; *path* names the subscription."""
        self._client, self._path = client, path

    async def pull(self) -> list[Received]:
        """Long-poll one batch; a quiet spell returns an empty list."""
        try:
            response = await self._client.pull(
                request={"subscription": self._path, "max_messages": _PULL_MAX},
                timeout=_PULL_SECONDS,
            )
        except DeadlineExceeded:
            return []
        return [
            Received(
                item.ack_id,
                dict(item.message.attributes),
                bytes(item.message.data),
            )
            for item in response.received_messages
        ]

    async def ack(self, ack_ids: Sequence[str]) -> None:
        """Acknowledge *ack_ids*."""
        await self._client.acknowledge(
            request={"subscription": self._path, "ack_ids": list(ack_ids)}
        )

    async def nack(self, ack_ids: Sequence[str]) -> None:
        """Return *ack_ids* to the subscription by zeroing their ack deadline."""
        await self._client.modify_ack_deadline(
            request={
                "subscription": self._path,
                "ack_ids": list(ack_ids),
                "ack_deadline_seconds": 0,
            }
        )


def batch_job_row(message: Received) -> UUID | None:
    """The job row a Batch notification names, from its `JobName` attribute; None when
    the job is not one of ours (`ge-<uuid>-<phase>[-rN]` or Skill2Env's shape)."""
    tail = message.attributes.get("JobName", "").rsplit("/jobs/", 1)[-1]
    if tail.startswith(_S2E_PREFIX):
        try:
            job_id = UUID(hex=tail[len(_S2E_PREFIX) :][:32])
        except ValueError:
            return None
        return job_id if tail.startswith(f"{_S2E_PREFIX}{job_id.hex}-") else None
    try:
        job_id = UUID(tail.removeprefix("ge-")[:36])
    except ValueError:
        return None
    return job_id if any(_names(tail, job_id, phase) for phase in BatchPhase) else None


def _names(tail: str, job_id: UUID, phase: BatchPhase) -> bool:
    """Whether *tail* is `batch_job_id(job_id, phase, attempt)` for some attempt."""
    base = batch_job_id(job_id, phase)
    if tail == base:
        return True
    retry = batch_job_id(job_id, phase, 1).removeprefix(base).removesuffix("1")
    attempt = tail.removeprefix(base + retry)
    return (
        attempt != tail
        and attempt.isdigit()
        and batch_job_id(job_id, phase, int(attempt)) == tail
    )


def cloud_run_execution(message: Received) -> str | None:
    """The full execution name a Cloud Run job's audit entry (the sink's message) ends;
    None for any other entry."""
    try:
        entry = json.loads(message.data)
        resource = entry["resource"]
        if (
            resource["type"] != "cloud_run_job"
            or entry["protoPayload"]["methodName"] != "/Jobs.RunJob"
        ):
            return None
        labels = resource["labels"]
        name = entry["labels"]["run.googleapis.com/execution_name"]
        return (
            f"projects/{labels['project_id']}/locations/{labels['location']}"
            f"/jobs/{labels['job_name']}/executions/{name}"
        )
    except (ValueError, KeyError, TypeError):
        return None


def plugin_batch_job(message: Received) -> str | None:
    """The plugin-run job id a state notice's `JobName` ends in; None for any other job.
    Batch names the project by number, the stored run by ID, so only the id matches."""
    name = message.attributes.get("JobName", "")
    tail = name.rsplit("/jobs/", 1)[-1]
    return tail if tail.startswith(PLUGIN_JOB_PREFIX) and "/jobs/" in name else None


def refinement_batch_job(message: Received) -> str | None:
    """The id of the job a refinement job's state notice names, which its usage line has
    too; None for a task's notice, which names no job."""
    project, found, batch_job = message.attributes.get("JobName", "").rpartition(
        "/jobs/"
    )
    return batch_job if project and found and batch_job else None


def relay_object_name(message: Received) -> tuple[UUID, str] | str | None:
    """The job and trial a bucket notice's `objectId` names, or the page subject of a
    job's own live file; any other object is dropped without decoding `data`."""
    name = message.attributes.get("objectId", "")
    return relay_notice(name) or job_notice(name)


def relay_announcement(name: tuple[UUID, str] | str) -> tuple[str, str]:
    """The channel and subject that open streams of that trial, or the job's pages,
    wait on."""
    if isinstance(name, str):
        return LIVE_CHANNEL, name
    return QUEUE_CHANNEL, relay_subject(*name)


@dataclass(frozen=True)
class CallRecordNotice:
    """A call record's finalize notice: its object, the metadata the callback set on it
    (`ge_call_records.object_metadata`), and its stored size."""

    object_name: str
    fields: tuple[tuple[str, str], ...]
    size_bytes: int | None
    object_created_at: datetime | None = None


def call_record_notice(message: Received) -> CallRecordNotice | None:
    """The record an object's notice names, from the resource the notice carries (the
    object is never read); None for another object or one with no owner or status."""
    name = message.attributes.get("objectId", "")
    if message.attributes.get("eventType") != "OBJECT_FINALIZE" or not name.startswith(
        "users/"
    ):
        return None
    try:
        resource = json.loads(message.data)
    except ValueError:
        return None
    fields = resource.get("metadata") if isinstance(resource, dict) else None
    if not isinstance(fields, dict) or not all(
        fields.get(k) for k in ("user_id", "call_id", "status", "key_kind")
    ):
        return None
    size = str(resource.get("size", ""))
    # Redelivery repeats the same payload, so an unusable time is stored empty and the
    # row's insert queues the backfill that reads it from the object. Review (#3191),
    # shown invalid: tests use no database (Tests rule 9); the insert's SQL test covers
    # the row, and test_a_legacy_insert_mid_backfill_queues_its_own_ask covers its ask.
    created: datetime | None
    try:
        created = datetime.fromisoformat(
            str(resource.get("timeCreated", "")).replace("Z", "+00:00")
        )
        if created.tzinfo is None:
            created = None
    except ValueError:
        created = None
    return CallRecordNotice(
        name,
        tuple(sorted((str(k), str(v)) for k, v in fields.items())),
        int(size) if size.isdecimal() else None,
        created,
    )


#: Index columns read as text, whole numbers or timestamps; cost is parsed apart.
_TEXT_FIELDS = (
    "call_id",
    "user_id",
    "key_kind",
    "se_key_prefix",
    "job_id",
    "trial_id",
    "saved_key",
    "session",
    "agent",
    "parent_agent",
    "trace_id",
    "traceparent",
    "model",
    "provider",
    "status",
    "error_code",
)
_COUNT_FIELDS = (
    "duration_ms",
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
_TIME_FIELDS = ("started_at", "first_token_at", "ended_at")


def _call_record_row(notice: CallRecordNotice) -> dict[str, Any]:
    """One index row; a value that does not parse is left empty, never guessed."""
    # Review 2026-11-10: the callback writes counts as str(int), and call_record_notice
    # requires every NOT NULL column, so no row can fail the batch's insert.
    fields = dict(notice.fields)
    row: dict[str, Any] = {k: fields.get(k) for k in _TEXT_FIELDS}
    for key in _COUNT_FIELDS:
        value = fields.get(key, "")
        row[key] = int(value) if value.removeprefix("-").isdigit() else None
    try:
        row["cost_usd"] = Decimal(fields["cost_usd"]) if "cost_usd" in fields else None
    except InvalidOperation:
        row["cost_usd"] = None
    for key in _TIME_FIELDS:
        raw = fields.get(key, "").replace("Z", "+00:00")
        try:
            row[key] = datetime.fromisoformat(raw) if raw else None
        except ValueError:
            row[key] = None
    row.update(
        object_name=notice.object_name,
        size_bytes=notice.size_bytes,
        object_created_at=notice.object_created_at,
    )
    return row


async def store_call_records(
    session: AsyncSession, notices: set[CallRecordNotice]
) -> None:
    """Index accepted calls and run contributions, then confirm unminted SE keys."""
    rows = [_call_record_row(n) for n in notices]
    for row in rows:
        row["run_summary_id"] = run_summary_id(row)
    from ge_worker.call_record_deletion import expiry_asks
    from ge_worker.settings import get_worker_settings

    days = get_worker_settings().gateway_calls_retention_days
    cutoff = datetime.now(UTC) - timedelta(days=days) if days is not None else None
    result = await session.execute(call_record_insert(rows))
    inserted = [dict(row) for row in result.mappings().all()]
    await apply_call_changes(session, [], inserted)
    expired = [
        n.object_name
        for n in notices
        if cutoff is not None
        and n.object_created_at is not None
        and n.object_created_at < cutoff
    ]
    if cutoff is not None and expired:
        await session.execute(expiry_asks(cutoff, names=expired))
    await confirm_se_keys(session, rows)


def call_record_insert(rows: list[dict[str, Any]]) -> Any:
    """Insert each notice unless its owner is tombstoned, asked for account deletion, or
    holds a deletion cutoff at or after the notice's creation time."""
    table = GatewayCallRecord.__table__
    keys = list(rows[0])
    source = sa.values(
        *(sa.column(key, table.c[key].type) for key in keys), name="call_notices"
    ).data([tuple(row[key] for key in keys) for row in rows])
    created = (
        sa.cast(source.c.object_created_at, table.c.object_created_at.type)
        if "object_created_at" in keys
        else sa.null()
    )
    # A notice with no time is indexed too. The recheck marks the owner's request
    # pending, and its pass settles the row by the object's own creation time.
    deleted = sa.exists().where(
        GatewayCallDeletion.user_id == source.c.user_id,
        sa.or_(
            GatewayCallDeletion.account_deleted.is_(True),
            created <= GatewayCallDeletion.cutoff,
        ),
    )
    return (
        insert(GatewayCallRecord)
        .from_select(
            keys,
            sa.select(
                *(sa.cast(source.c[key], table.c[key].type) for key in keys)
            ).where(~tombstoned(source.c.user_id), ~deleted),
        )
        .on_conflict_do_nothing(index_elements=["object_name"])
        .returning(*COUNTED_COLUMNS)
    )


async def queue_tombstoned_records(
    session: AsyncSession, notices: set[CallRecordNotice]
) -> None:
    """After a notice commits, mark pending each owner request that may cover it
    (account deletion, a later cutoff or no notice time); queue tombstoned owners."""
    from ge_worker.call_record_deletion import queue_tombstone_owners, tombstoned_owners

    owners = {dict(notice.fields)["user_id"] for notice in notices}
    relevant = [
        sa.and_(
            GatewayCallDeletion.user_id == dict(notice.fields)["user_id"],
            sa.or_(
                GatewayCallDeletion.account_deleted.is_(True),
                sa.true()
                if notice.object_created_at is None
                else GatewayCallDeletion.cutoff >= notice.object_created_at,
            ),
        )
        for notice in notices
    ]
    if relevant:
        await session.execute(
            sa.update(GatewayCallDeletion).where(sa.or_(*relevant)).values(pending=True)
        )
    deleted = list(
        await session.scalars(tombstoned_owners().where(Identity.user_id.in_(owners)))
    )
    await queue_tombstone_owners(session, deleted)


async def confirm_se_keys(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Set each live, unminted SE key's minted_at to its earliest call among *rows*,
    in one UPDATE guarded by minted_at IS NULL."""
    confirmed: dict[tuple[str, str], datetime] = {}
    now = datetime.now(UTC)
    for row in rows:
        prefix = row.get("se_key_prefix")
        if row.get("key_kind") != "se" or not prefix:
            continue
        key = (str(prefix), str(row["user_id"]))
        seen = row.get("started_at") or now
        prior = confirmed.get(key)
        if prior is None or seen < prior:
            confirmed[key] = seen
    if not confirmed:
        return
    ordered = sorted(confirmed.items())
    await session.execute(
        sa.text(
            "UPDATE se_key_access AS s "
            "SET minted_at = v.confirmed_at "
            "FROM unnest("
            "CAST(:prefixes AS text[]), "
            "CAST(:user_ids AS text[]), "
            "CAST(:confirmed_ats AS timestamptz[])"
            ") AS v(prefix, user_id, confirmed_at) "
            "WHERE s.prefix = v.prefix "
            "AND s.user_id = v.user_id "
            "AND s.released_at IS NULL "
            "AND s.minted_at IS NULL"
        ),
        {
            "prefixes": [prefix for (prefix, _), _ in ordered],
            "user_ids": [user_id for (_, user_id), _ in ordered],
            "confirmed_ats": [seen for _, seen in ordered],
        },
    )


@dataclass(frozen=True)
class Route:
    """How one subscription's messages find rows: what a message names, and the
    tables whose column holds that name, with the conditions that keep a row live.
    *announce* turns a name into the channel and subject notified in the same
    commit; *store* writes rows of its own from the names in that commit;
    *skips_are_normal* silences the "not ours" log for a prefix shared with objects
    the route never parses."""

    name: str
    parse: Callable[[Received], Any | None]
    columns: tuple[tuple[WakeTable, Any, tuple[Any, ...]], ...]
    announce: Callable[[Any], tuple[str, str]] | None = None
    store: Callable[[AsyncSession, set[Any]], Awaitable[None]] | None = None
    #: Does all of the route's work itself, before the ack.
    settle: Callable[[set[Any]], Awaitable[None]] | None = None
    skips_are_normal: bool = False
    after_commit: Callable[[AsyncSession, set[Any]], Awaitable[None]] | None = None


BATCH_EVENTS = Route(
    "batch",
    batch_job_row,
    ((JOBS, JobSubmission.job_id, (JobSubmission.status.in_(_LIVE_JOB),)),),
)
RUN_EVENTS = Route(
    "run",
    cloud_run_execution,
    (
        (PLUGIN_RUNS, Analysis.execution, (Analysis.status == AnalysisStatus.QUEUED,)),
        (
            TASK_QA,
            TaskQaSession.execution,
            (TaskQaSession.status.in_(("starting", "running")),),
        ),
        (
            TRACE_CONVERSIONS,
            TraceGroup.execution,
            (TraceGroup.status == TraceGroupStatus.CONVERTING.value,),
        ),
    ),
)


def run_events(search: CloudRunJobs | None) -> Route:
    """Attach the configured Search job to the existing Cloud Run subscription."""
    if search is None:
        return RUN_EVENTS

    async def notify(session: AsyncSession, names: set[str]) -> None:
        """Notify exact Search waiters in the transaction that records plugin looks."""
        for name in names:
            try:
                execution = search.execution_name(name)
            except ValueError:
                continue
            await session.execute(
                sa.select(
                    sa.func.pg_notify(QUEUE_CHANNEL, execution_subject(execution))
                )
            )

    return replace(RUN_EVENTS, store=notify)


PLUGIN_BATCH_EVENTS = Route(
    "plugin-batch",
    plugin_batch_job,
    (
        (
            PLUGIN_RUNS,
            sa.func.split_part(Analysis.execution, "/jobs/", 2),
            (Analysis.status == AnalysisStatus.QUEUED,),
        ),
    ),
)

RELAY_EVENTS = Route(
    "relay",
    relay_object_name,
    (),
    announce=relay_announcement,
    skips_are_normal=True,
)

GATEWAY_CALL_EVENTS = Route(
    "gateway-calls",
    call_record_notice,
    (),
    store=store_call_records,
    after_commit=queue_tombstoned_records,
)


def refinement_events(ends: RefinementEnds) -> Route:
    """The refinement jobs' route: *ends* reads each named job and books it."""
    return Route("refinement", refinement_batch_job, (), settle=ends.settle_named)


Wake = Callable[[list[Any], WakeTable], Awaitable[int]]


class EventConsumer:
    """Reads each configured subscription and turns its messages into row looks."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        deployment: str,
        wake: Wake,
        subscriptions: Sequence[tuple[Route, Subscription]],
    ) -> None:
        """*wake* signals the workflows of the given rows of a table."""
        self._sessions, self._deployment, self._wake = sessionmaker, deployment, wake
        self._subscriptions = subscriptions

    async def run(self, stop: asyncio.Event) -> None:
        """Consume every subscription until *stop* is set."""
        await asyncio.gather(
            *(self._loop(route, sub, stop) for route, sub in self._subscriptions)
        )

    async def _loop(self, route: Route, sub: Subscription, stop: asyncio.Event) -> None:
        """Pull and handle batches; a failed pull or commit acks nothing and retries."""
        while not stop.is_set():
            try:
                batch = await sub.pull()
                if batch:
                    await self.handle(route, sub, batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- the consumer outlives one fault
                logger.warning("%s events failed: %s", route.name, scrub(str(exc)))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), _RETRY_SECONDS)

    async def handle(
        self, route: Route, sub: Subscription, batch: Sequence[Received]
    ) -> None:
        """Commit one look per named row, ack the batch, then wake each row once; a
        failed commit nacks it, and an unparseable message or one not ours is acked."""
        names: set[Any] = set()
        for message in batch:
            # A parser returns None for a malformed payload; an exception is a bug, so
            # it leaves the batch unacked and the subscription redelivers it.
            name = route.parse(message)
            if name is not None:
                names.add(name)
            elif not route.skips_are_normal:
                logger.info(
                    "%s event not ours or unparseable: %s",
                    route.name,
                    scrub(str(message.attributes)),
                )
        try:
            woken = await self._commit(route, names)
        except Exception:
            await sub.nack([m.ack_id for m in batch])
            raise
        await sub.ack([m.ack_id for m in batch])
        for table, keys in woken.items():
            try:
                await self._wake(keys, table)
            except Exception as exc:  # noqa: BLE001 -- the look stays; the dispatcher wakes it
                logger.warning("%s wake failed: %s", route.name, scrub(str(exc)))

    async def _commit(
        self, route: Route, names: set[Any]
    ) -> dict[WakeTable, list[Any]]:
        """Set `look_at` on every active row of this deployment the names match, and
        announce each name the route announces, all in one commit; the rows' ids by
        table."""
        woken: dict[WakeTable, list[Any]] = {}
        if not names:
            return woken
        if route.settle is not None:
            await route.settle(names)
            return woken
        async with self._sessions() as session:
            if route.store is not None:
                await route.store(session, names)
            if route.announce is not None:
                for name in names:
                    await session.execute(
                        sa.select(sa.func.pg_notify(*route.announce(name)))
                    )
            for table, column, live in route.columns:
                ids = list(
                    await session.scalars(
                        sa.update(table.model)
                        .where(*table.owned(self._deployment), *live, column.in_(names))
                        .values(look_at=sa.func.now())
                        .returning(table.keys[0])
                    )
                )
                if ids:
                    woken[table] = ids
            await session.commit()
            if route.after_commit is not None:
                await route.after_commit(session, names)
                await session.commit()
        return woken


async def build_event_consumer(
    worker: Any,
    core_settings: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    wake: Wake,
    ends: RefinementEnds | None = None,
    *,
    search: CloudRunJobs | None = None,
) -> EventConsumer | None:
    """The consumer of the subscriptions *worker* names, pulling as the Batch worker
    account; None when it names none. *ends* books the refinement jobs."""
    paths = (
        (BATCH_EVENTS, worker.batch_events_subscription),
        (run_events(search), worker.run_events_subscription),
        (PLUGIN_BATCH_EVENTS, worker.plugin_batch_events_subscription),
        (RELAY_EVENTS, worker.relay_events_subscription),
        (GATEWAY_CALL_EVENTS, worker.gateway_calls_subscription),
    )
    configured = [(route, path) for route, path in paths if path]
    if ends is not None and worker.refinement_events_subscription:
        configured.append(
            (refinement_events(ends), worker.refinement_events_subscription)
        )
    if not configured:
        return None
    from google.pubsub_v1 import SubscriberAsyncClient

    from ge_core.adapters.factory import gcp_worker_credentials

    client = SubscriberAsyncClient(
        credentials=await gcp_worker_credentials(core_settings)
    )
    return EventConsumer(
        sessionmaker,
        core_settings.deployment,
        wake,
        [(route, PubSubSubscription(client, path)) for route, path in configured],
    )
