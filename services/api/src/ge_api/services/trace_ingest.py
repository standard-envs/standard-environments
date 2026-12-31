"""Live workflow runs: numbered step batches from a user's own agents, and their end.

No function here checks a key: its caller has settled the workflow and the run name."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Self
from uuid import UUID, uuid4

import sqlalchemy as sa
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    RefinementJob,
    TraceFolder,
    TraceRun,
    TraceSession,
    WorkflowRunEvent,
    WorkflowRunEventCall,
)
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_api.db.tables.traces import SOURCE_URL_PATTERN
from ge_api.services.live_changes import notify_refinement, notify_trace_run
from ge_api.services.live_metrics import BatchCounts, count_batch, fold
from ge_api.services.local_transfer import LocalTransfer, record_upload
from ge_api.services.worker_wakes import QUEUE_CHANNEL, RUN_END_EVENTS_SUBJECT
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_cli_core.workflow_names import clean_lane
from ge_cli_core.workflow_outcomes import WorkflowOutcomes
from ge_core.gcp_batch.objects import CreateOnlyObjectStore, NamedObjectMissing
from ge_core.live.cost import estimate_live_cost
from ge_core.live_relay import MAX_BATCH_NUMBER, workflow_batch_name
from ge_core.live_trajectory import MAX_LIVE_STREAM_BYTES, LiveStepBatch, LiveTailCursor
from ge_core.models.self_hosted import MODEL_ID_MAX_BYTES

#: A Postgres btree row's text budget, measured where the constant is defined.
NAME_MAX_BYTES = MODEL_ID_MAX_BYTES
DEFAULT_LANE = "default"
_PLAIN_ID = re.compile(r"[A-Za-z0-9-]+")
_BIGINT_MAX = 2**63 - 1
_INTEGER_MAX = 2**31 - 1
#: Stored batches name no file: the reader's model asks for a cursor, and the sender's
#: path and inode stay on its machine.
_NO_CURSOR = LiveTailCursor(
    source="", device=0, inode=0, offset=0, checkpoint_sha256="", event_count=0
)


class WorkflowGone(Exception):
    """The workflow does not exist, or it was deleted, or the job whose run this is
    ended, while the request ran."""


class RunNotFound(Exception):
    """The workflow has no such run, or the run has no such session."""


class BatchTooLarge(Exception):
    """A batch whose masked form is larger than a live reader takes."""


class StoreUnavailable(Exception):
    """The batch store is missing, refuses the API or cannot be reached."""


class BatchRefused(Exception):
    """A batch that does not follow the last stored one; nothing was written."""

    def __init__(self, code: str, last_batch: int, last_step_id: int) -> None:
        """Keep the counters the sender resumes from."""
        super().__init__(
            f"the next batch is {last_batch + 1} and its first step is "
            f"{last_step_id + 1}"
        )
        self.code = code
        self.last_batch = last_batch
        self.last_step_id = last_step_id


def clean_name(value: str) -> str:
    """*value* trimmed; ValueError when empty, unprintable or too long to index."""
    name = value.strip()
    if not name or not name.isprintable():
        raise ValueError("must be printable text and not empty")
    if len(name.encode()) > NAME_MAX_BYTES:
        raise ValueError(f"must be at most {NAME_MAX_BYTES} bytes")
    return name


Name = Annotated[str, AfterValidator(clean_name)]
Lane = Annotated[str, AfterValidator(clean_lane)]


def require_indexable(**names: str | None) -> None:
    """Refuse names that share an index row and together pass its budget."""
    if len("".join(name or "" for name in names.values()).encode()) > NAME_MAX_BYTES:
        raise ValueError(
            f"{' and '.join(names)} together must be at most {NAME_MAX_BYTES} bytes"
        )


def run_folder(started_at: datetime, run_id: UUID, lead_session: str | None) -> str:
    """The run's UTC start, then 8 characters of its lead session's id, or of *run_id*
    where that id is missing or not plain; rex-agent-teams names its runs this way."""
    plain = lead_session and _PLAIN_ID.fullmatch(lead_session)
    lead = lead_session if lead_session and plain else str(run_id)
    return f"{started_at.astimezone(UTC):%Y-%m-%d-%H%M%S}-{lead[:8]}"


class SentSession(BaseModel):
    """One numbered batch of a session's finished steps, whatever run it is of."""

    model_config = ConfigDict(extra="forbid")

    cli: Name
    session: Name
    seat: Name | None = None
    parent_session: Name | None = None
    batch: int = Field(ge=1, le=MAX_BATCH_NUMBER)
    steps: list[dict[str, Any]]
    model_name: Name | None = None
    agent_version: Name | None = None
    total_tokens: int | None = Field(default=None, ge=0, le=_BIGINT_MAX)
    estimated_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    #: When a run recorded elsewhere started; only the batch that makes the run uses it.
    started_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _steps_run_on(self) -> Self:
        """Require indexable names and step ids that count up by one."""
        require_indexable(cli=self.cli, session=self.session)
        first = self.steps[0].get("step_id") if self.steps else None
        for offset, step in enumerate(self.steps):
            step_id = step.get("step_id")
            # `type`, since JSON's true is an int to Python.
            if type(step_id) is not int or type(first) is not int or first < 1:
                raise ValueError("each step needs a step_id counting from 1")
            if step_id != first + offset:
                raise ValueError("step ids must follow each other with no gap")
            if step_id > _INTEGER_MAX:
                raise ValueError(f"a step id is at most {_INTEGER_MAX}")
        return self


class SessionBatch(SentSession):
    """One batch of a session of the run that the sender names."""

    lane: Lane = DEFAULT_LANE
    run: Name
    #: Clears the end of the session and its run: the CLI resumed the session.
    reopen: bool = False

    @model_validator(mode="after")
    def _run_is_indexable(self) -> Self:
        """Require a lane and a run that fit one index row."""
        require_indexable(lane=self.lane, run=self.run)
        return self


@dataclass(frozen=True, slots=True)
class RunSource:
    """The workflow and job a run is kept from, when it is not its own workflow's."""

    workflow_id: UUID | None = None
    job_id: UUID | None = None


_ITS_OWN = RunSource()


class RunEnd(BaseModel):
    """The run to end, or with a CLI and session only that session of it."""

    model_config = ConfigDict(extra="forbid")

    lane: Lane = DEFAULT_LANE
    run: Name
    cli: Name | None = None
    session: Name | None = None
    outcomes: WorkflowOutcomes | None = None

    @model_validator(mode="after")
    def _session_is_whole(self) -> RunEnd:
        """Require the CLI and the session together, or neither."""
        if (self.cli is None) != (self.session is None):
            raise ValueError("cli and session go together")
        if self.session is not None and self.outcomes is not None:
            raise ValueError("outcomes belong to the whole run")
        require_indexable(lane=self.lane, run=self.run)
        require_indexable(cli=self.cli, session=self.session)
        return self


class BatchReceipt(BaseModel):
    """What the server holds for the session after a batch."""

    run_id: UUID
    session_id: UUID
    stored: bool
    last_batch: int
    last_step_id: int
    #: True for the batch that made the run.
    new_run: bool = False


class EndReceipt(BaseModel):
    """When the named run or session ended."""

    run_id: UUID
    ended_at: datetime
    event_id: UUID | None = Field(
        default=None,
        description="The run's one event, the same each time it is sent; null when the "
        "request carried no event, so nothing will come of this end",
    )


#: No agent's log is older than this.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a batch belongs: ids are None until its first batch makes the rows."""

    #: Under whose name its files are stored (`TraceFolder.files_owner`).
    owner_id: str
    run_id: UUID | None = None
    folder: str | None = None
    session_id: UUID | None = None
    last_batch: int | None = None
    step_count: int | None = None
    #: Whether this request made the run.
    new_run: bool = False


def is_run(workflow_id: UUID, lane: str, name: str) -> sa.ColumnElement[bool]:
    """Match the one run of this name in the workflow's lane."""
    return sa.and_(
        TraceRun.workflow_id == workflow_id,
        TraceRun.lane == lane,
        TraceRun.name == name,
    )


@contextmanager
def _batch_store() -> Iterator[None]:
    """Turn any failed call to the batch store into `StoreUnavailable`."""
    try:
        yield
    except (GoogleAPIError, GoogleAuthError, OSError) as exc:
        raise StoreUnavailable from exc


def _check_source_url(source_url: str | None) -> None:
    """Reject links that do not match the run's database constraint."""
    if source_url is not None and not re.match(SOURCE_URL_PATTERN, source_url):
        raise ValueError("source_url must be an http or https link")


async def start_run(
    session: AsyncSession,
    workflow_id: UUID,
    run: str,
    *,
    lane: str,
    source_url: str | None,
) -> None:
    """Make the run before its first batch, with a link to what started it; one that
    exists is left as it is. The caller commits."""
    # The names a batch would give it, so that later batches find this run.
    lane, run = clean_lane(lane), clean_name(run)
    require_indexable(lane=lane, run=run)
    _check_source_url(source_url)
    # FOR SHARE serializes run creation with lane deletion's FOR NO KEY UPDATE while
    # allowing concurrent run creation and end_run's FK FOR KEY SHARE.
    files_owner = await session.scalar(
        sa.select(TraceFolder.files_owner)
        .where(TraceFolder.folder_id == workflow_id)
        .with_for_update(read=True)
    )
    if files_owner is None:  # Removed, or deleted and kept for a while.
        raise WorkflowGone
    now = datetime.now(UTC)
    await _ensure_run(
        session,
        workflow_id,
        files_owner,
        lane,
        run,
        now,
        None,
        now,
        _ITS_OWN,
        source_url,
    )


async def add_batch(
    sessions: async_sessionmaker[AsyncSession],
    store: CreateOnlyObjectStore,
    workflow_id: UUID,
    batch: SessionBatch,
    *,
    n_bytes: int,
    se_key_prefix: str | None = None,
    source: RunSource = _ITS_OWN,
    source_url: str | None = None,
) -> BatchReceipt:
    """Store the session's next batch once and wake its readers; a repeat changes
    nothing, and no database connection is held while the object is written."""
    _check_source_url(source_url)
    async with sessions() as db:
        place = await _place(db, workflow_id, batch)
    last_batch, last_step = place.last_batch or 0, place.step_count or 0
    if (
        batch.batch <= last_batch
        and place.run_id is not None
        and place.session_id is not None
    ):
        return BatchReceipt(
            run_id=place.run_id,
            session_id=place.session_id,
            stored=False,
            last_batch=last_batch,
            last_step_id=last_step,
        )
    if batch.batch != last_batch + 1:
        raise BatchRefused("batch_gap", last_batch, last_step)
    if batch.steps and batch.steps[0]["step_id"] != last_step + 1:
        raise BatchRefused("step_gap", last_batch, last_step)
    record, body, priced = await asyncio.to_thread(_stored_form, batch, last_step)
    # Masking can lengthen a step, and the reader stops for good at a larger object.
    if len(body) > MAX_LIVE_STREAM_BYTES:
        raise BatchTooLarge
    if place.session_id is None:
        place = await _make_place(
            sessions, workflow_id, batch, se_key_prefix, source, source_url
        )
    if place.folder is None or place.session_id is None:
        raise WorkflowGone

    name = workflow_batch_name(
        place.owner_id,
        workflow_id,
        batch.lane,
        place.folder,
        place.session_id,
        batch.batch,
    )
    # Review, shown invalid: "write the `-trials/` markers, or `trials()` misses a
    # session past 4,096 names". Nothing lists a workflow's sessions from the store:
    # they are `trace_sessions` rows, and a reader is given the one session it reads.
    with _batch_store():
        wrote = await store.write_new(name, body)
    if not wrote:
        # An earlier try stored this number and never reached the row. Its object is
        # what readers see, so the row takes its steps, but this request's own size. It
        # is whole, since both stores write all or nothing; only a deletion removes it.
        with _batch_store():
            try:
                body = await store.read_prefix(name, MAX_LIVE_STREAM_BYTES)
            except NamedObjectMissing as exc:
                raise WorkflowGone from exc
        record, priced = await asyncio.to_thread(_recovered, body)
    # Review, shown invalid: "guard this, or a step that raises stalls its session". Of
    # 850,489 steps with odd JSON put in, none raised; a guard would hide a real bug.
    counts = await asyncio.to_thread(count_batch, record.steps, batch.cli)
    try:
        return await _record(
            sessions,
            workflow_id,
            place,
            batch,
            record,
            n_bytes=n_bytes,
            wrote=wrote,
            priced=priced,
            counts=counts,
        )
    except WorkflowGone:
        try:
            await store.delete_prefix(name)
        except Exception:  # noqa: BLE001 -- retry any failed storage delete
            # The folder's original cleanup may have finished before this write. Only
            # the run's own: its workflow may be there still, with every other run.
            async with sessions() as db, db.begin():
                db.add(
                    GatewayCallWork(
                        kind="workflow",
                        subject=json.dumps(
                            [
                                place.owner_id,
                                str(workflow_id),
                                batch.lane,
                                place.folder,
                            ],
                            ensure_ascii=False,
                        ),
                    )
                )
        raise


async def end_run(
    session: AsyncSession,
    workflow_id: UUID,
    run: str,
    *,
    lane: str = DEFAULT_LANE,
    cli: str | None = None,
    cli_session_id: str | None = None,
    event: bool = False,
    se_key_prefix: str | None = None,
    outcomes: WorkflowOutcomes | None = None,
) -> EndReceipt:
    """End the run and its open sessions, or only the session named, once. With *event*,
    also keep the run's one end event, and log the call when a key sent it."""
    # FOR NO KEY UPDATE, as in `_record`: a second end waits and sees the first one's.
    row = await session.scalar(
        sa.select(TraceRun)
        .where(is_run(workflow_id, lane, run))
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise RunNotFound
    wanted = sa.select(TraceSession).where(TraceSession.run_id == row.run_id)
    if cli_session_id is not None:
        wanted = wanted.where(
            TraceSession.cli == cli, TraceSession.cli_session_id == cli_session_id
        )
    named = list(
        await session.scalars(
            wanted.order_by(TraceSession.session_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    )
    if cli_session_id is not None and not named:
        raise RunNotFound
    now = datetime.now(UTC)
    ending = [one for one in named if one.ended_at is None]
    for one in ending:
        one.ended_at = now
    run_ends = cli_session_id is None and row.ended_at is None
    if run_ends:
        row.ended_at = now
    reported = False
    if outcomes is not None and row.outcomes is None:
        row.outcomes = await asyncio.to_thread(outcomes.masked_dump)
        reported = True
    owner_id = await _record_volume(session, workflow_id, named)
    if ending or run_ends or reported:
        await session.flush()
        if run_ends:
            if owner_id is None:
                owner_id = await session.scalar(
                    sa.select(TraceFolder.files_owner).where(
                        TraceFolder.folder_id == workflow_id
                    )
                )
            if owner_id is not None:
                _queue_run_save(session, owner_id, workflow_id, row.run_id)
        await notify_trace_run(
            session,
            row.run_id,
            session_ids=[one.session_id for one in ending],
            workflow_id=workflow_id if run_ends or reported else None,
        )
    ended_at = named[0].ended_at if cli_session_id is not None else row.ended_at
    assert ended_at is not None
    event_id = (
        await _keep_event(session, row, at=now, se_key_prefix=se_key_prefix)
        if event
        else None
    )
    return EndReceipt(run_id=row.run_id, ended_at=ended_at, event_id=event_id)


async def _keep_event(
    session: AsyncSession, run: TraceRun, *, at: datetime, se_key_prefix: str | None
) -> UUID:
    """The run's one end event, written and queued for delivery if it has none yet; the
    caller holds the run's row, so two at once write one."""
    event_id = await session.scalar(
        pg_insert(WorkflowRunEvent)
        .values(
            event_id=uuid4(),
            workflow_id=run.workflow_id,
            run_id=run.run_id,
            at=at,
            ended_at=run.ended_at,
            se_key_prefix=se_key_prefix,
        )
        .on_conflict_do_nothing(index_elements=["run_id"])
        .returning(WorkflowRunEvent.event_id)
    )
    if event_id is None:
        event_id = await session.scalar(
            sa.select(WorkflowRunEvent.event_id).where(
                WorkflowRunEvent.run_id == run.run_id
            )
        )
        assert event_id is not None
        outcome = "repeated"
    else:
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, RUN_END_EVENTS_SUBJECT))
        )
        outcome = "accepted"
    if se_key_prefix is not None:
        await log_event_call(
            session, run.workflow_id, outcome, at=at, run_id=run.run_id
        )
    return event_id


async def log_event_call(
    session: AsyncSession,
    workflow_id: UUID,
    outcome: str,
    *,
    at: datetime,
    run_id: UUID | None,
) -> None:
    """Add one call made with the workflow's key to its log, and tell open pages."""
    session.add(
        WorkflowRunEventCall(
            workflow_id=workflow_id, at=at, outcome=outcome, run_id=run_id
        )
    )
    await notify_refinement(session, workflow_id)


async def _place(db: AsyncSession, workflow_id: UUID, batch: SessionBatch) -> _Place:
    """Read whose files they are with the batch's run and session, in one query."""
    row = (
        await db.execute(
            sa.select(
                TraceFolder.files_owner,
                TraceRun.run_id,
                TraceRun.folder,
                TraceSession.session_id,
                TraceSession.last_batch,
                TraceSession.step_count,
            )
            .select_from(TraceFolder)
            .outerjoin(TraceRun, is_run(workflow_id, batch.lane, batch.run))
            .outerjoin(
                TraceSession,
                sa.and_(
                    TraceSession.run_id == TraceRun.run_id,
                    TraceSession.cli == batch.cli,
                    TraceSession.cli_session_id == batch.session,
                ),
            )
            .where(TraceFolder.folder_id == workflow_id)
        )
    ).one_or_none()
    if row is None or row[0] is None:  # Removed, or deleted and kept for a while.
        raise WorkflowGone
    return _Place(*row)


async def _pending_run_cleanup(
    db: AsyncSession, owner_id: str, workflow_id: UUID, lane: str, folder: str
) -> bool:
    """Whether an outstanding deletion targets *folder* under this workflow lane."""
    subject = json.dumps([owner_id, str(workflow_id), lane, folder], ensure_ascii=False)
    found = await db.scalar(
        sa.select(GatewayCallWork.work_id)
        .where(GatewayCallWork.kind == "workflow", GatewayCallWork.subject == subject)
        .limit(1)
    )
    return found is not None


async def _ensure_run(
    db: AsyncSession,
    workflow_id: UUID,
    owner_id: str,
    lane: str,
    name: str,
    now: datetime,
    lead_session: str | None,
    started: datetime,
    source: RunSource,
    source_url: str | None = None,
) -> bool:
    """Insert the run unless it exists, tell the workflow's readers of a new one and
    answer whether this call made it."""
    run_id = uuid4()
    made: UUID | None = None
    try:
        async with db.begin_nested():
            # Two runs one session starts in the same second, or a run recreated before
            # an earlier delete's GCS cleanup finishes, take a fresh run_id folder.
            for lead in dict.fromkeys((lead_session, None)):
                folder = run_folder(started, run_id, lead)
                if await _pending_run_cleanup(db, owner_id, workflow_id, lane, folder):
                    if lead is not None:
                        continue
                    run_id = uuid4()
                    folder = run_folder(started, run_id, None)
                made = await db.scalar(
                    pg_insert(TraceRun)
                    .values(
                        run_id=run_id,
                        workflow_id=workflow_id,
                        lane=lane,
                        name=name,
                        folder=folder,
                        started_at=started,
                        last_event_at=now,
                        source_workflow_id=source.workflow_id,
                        source_job_id=source.job_id,
                        source_url=source_url,
                    )
                    .on_conflict_do_nothing()
                    .returning(TraceRun.run_id)
                )
                if made is not None:
                    break
    except IntegrityError as exc:
        # 23503 is foreign_key_violation: the workflow, or the one the run is kept from,
        # went after it was read.
        if getattr(exc.orig, "sqlstate", None) != "23503":
            raise
        raise WorkflowGone from exc
    if made is not None:
        await notify_trace_run(db, made, workflow_id=workflow_id)
    return made is not None


async def _hold_job(db: AsyncSession, source: RunSource) -> None:
    """Keep the run's job from ending until the caller commits, so that `finish_job`
    sees the run it has to end; raise `WorkflowGone` when it ended already."""
    # The workflow first, as its deletion does, or each could wait for the other.
    await db.execute(
        sa.select(TraceFolder.folder_id)
        .where(TraceFolder.folder_id == source.workflow_id)
        .with_for_update(read=True, key_share=True)
    )
    job = await db.scalar(
        sa.select(RefinementJob)
        .where(RefinementJob.job_id == source.job_id)
        .with_for_update(read=True)
    )
    if job is None or job.ended_at is not None:
        raise WorkflowGone


async def _make_place(
    sessions: async_sessionmaker[AsyncSession],
    workflow_id: UUID,
    batch: SessionBatch,
    se_key_prefix: str | None,
    source: RunSource,
    source_url: str | None,
) -> _Place:
    """Make the run and session a first batch names, since its object's path needs
    their ids; rows another request made first are read, not replaced."""
    now = datetime.now(UTC)
    # A sent start a run can't have had (before 1970, or after now) is this clock.
    sent = batch.started_at
    started = sent if sent and _EPOCH <= sent <= now else now
    async with sessions() as db, db.begin():
        if source.job_id is not None:
            await _hold_job(db, source)
        # FOR SHARE serializes run creation with lane deletion's FOR NO KEY UPDATE.
        owner_id = await db.scalar(
            sa.select(TraceFolder.files_owner)
            .where(TraceFolder.folder_id == workflow_id)
            .with_for_update(read=True)
        )
        if owner_id is None:
            raise WorkflowGone
        lead = batch.parent_session or batch.session
        made_run = await _ensure_run(
            db,
            workflow_id,
            owner_id,
            batch.lane,
            batch.run,
            now,
            lead,
            started,
            source,
            source_url=source_url,
        )
        run_id = await db.scalar(
            sa.select(TraceRun.run_id)
            .where(is_run(workflow_id, batch.lane, batch.run))
            .with_for_update(key_share=True)
        )
        if run_id is None:
            raise WorkflowGone
        made = await db.scalar(
            pg_insert(TraceSession)
            .values(
                session_id=uuid4(),
                run_id=run_id,
                cli=batch.cli,
                cli_session_id=batch.session,
                parent_cli_session_id=batch.parent_session,
                seat=batch.seat,
                se_key_prefix=se_key_prefix,
                started_at=now,
                last_event_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    TraceSession.run_id,
                    TraceSession.cli,
                    TraceSession.cli_session_id,
                ]
            )
            .returning(TraceSession.session_id)
        )
        if made is not None:
            await notify_trace_run(db, run_id)
        place = await _place(db, workflow_id, batch)
        return replace(place, new_run=made_run)


def _step_cost(step: dict[str, Any]) -> float | None:
    """The price of one agent step, or ``None`` when its model or usage is unpriced."""
    if step.get("source") != "agent":
        return 0.0
    metrics = step.get("metrics")
    if not isinstance(metrics, dict):
        return None
    sent = metrics.get("cost_usd")
    if not isinstance(sent, bool) and isinstance(sent, (int, float)):
        try:
            cost = float(sent)
        except OverflowError:
            cost = math.nan
        if math.isfinite(cost) and cost >= 0:
            return cost
    extra = metrics.get("extra")
    if extra is None:
        extra = {}
    elif not isinstance(extra, dict):
        return None
    creation = extra.get("cache_creation")
    if creation is None:
        hour = 0
    elif not isinstance(creation, dict):
        return None
    else:
        hour = creation.get("ephemeral_1h_input_tokens", 0)
    writes = extra.get("cache_creation_input_tokens")
    if writes is None:
        writes = extra.get("cache_write_input_tokens", 0)
    # A step that names no 1-hour count is priced at the 5-minute rate. The
    # projector's `_metrics` folds cache writes into one total; no live reader uses it.
    usage = {
        "input_tokens": metrics.get("prompt_tokens"),
        "output_tokens": metrics.get("completion_tokens"),
        "cached_input_tokens": metrics.get("cached_tokens", 0),
        "cache_write_input_tokens": writes,
        "cache_write_1h_input_tokens": hour,
    }
    # Zero tokens cost nothing on any model; a missing count is None and stays unpriced.
    if all(type(count) is int and count == 0 for count in usage.values()):
        return 0.0
    return estimate_live_cost(step.get("model_name"), usage)


def _recovered(body: bytes) -> tuple[LiveStepBatch, float | None]:
    """The stored batch and its price, read back off the event loop."""
    record = LiveStepBatch.model_validate_json(body)
    return record, _price_steps(record.steps)


def _price_steps(steps: list[dict[str, Any]]) -> float | None:
    """The sum of the steps' prices, or ``None`` when one agent step has none.

    Review (PR 4341): price the batch in one LiteLLM call. Measured in the lane,
    scaled up from smaller inputs: pricing the smallest steps costs 0.659 us/byte
    against 1.660 for masking one step of short strings, which main does today.
    A sum of steps cannot be priced at once, since a long prompt has a higher rate.
    Both wait on live uploads in their own process (STA-1273).
    """
    total = 0.0
    for step in steps:
        cost = _step_cost(step)
        if cost is None:
            return None
        total += cost
    return total if math.isfinite(total) else None


def _stored_form(
    batch: SessionBatch, last_step: int
) -> tuple[LiveStepBatch, bytes, float | None]:
    """The masked batch in the shape `LiveRelayReader` reads, its bytes and price."""
    record = LiveStepBatch(
        cursor=_NO_CURSOR,
        steps=scrub_structure(batch.steps, scrub),
        last_step_id=last_step + len(batch.steps),
        model_name=batch.model_name,
        agent_version=batch.agent_version,
        estimated_cost_usd=batch.estimated_cost_usd,
        total_tokens=batch.total_tokens,
    )
    return record, record.model_dump_json().encode() + b"\n", _price_steps(record.steps)


async def _record(
    sessions: async_sessionmaker[AsyncSession],
    workflow_id: UUID,
    place: _Place,
    batch: SessionBatch,
    record: LiveStepBatch,
    *,
    n_bytes: int,
    wrote: bool,
    priced: float | None,
    counts: BatchCounts,
) -> BatchReceipt:
    """Move the session on to the stored batch and wake its readers in one short
    transaction, locking the run before its session as `end_run` does."""
    now = datetime.now(UTC)
    # `key_share` without `read` is FOR NO KEY UPDATE, so two senders of one number wait
    # here for each other and the second sees the first one's row.
    async with sessions() as db, db.begin():
        run = await db.scalar(
            sa.select(TraceRun)
            .where(TraceRun.run_id == place.run_id)
            .with_for_update(key_share=True)
        )
        # Review, shown invalid: "refuse a batch whose workflow was deleted while it was
        # written". Its row and its object, under the former owner, go with the workflow
        # on its date. `_place` and the revoked key refuse the next one.
        if run is None:
            raise WorkflowGone
        row = await db.scalar(
            sa.select(TraceSession)
            .where(TraceSession.session_id == place.session_id)
            .with_for_update(key_share=True)
        )
        if row is None:
            raise WorkflowGone
        # Review (PR 4293), shown invalid: "refuse a batch once the run has ended". An
        # agent's last text can be written after its end is sent, so a late batch is
        # stored and shown and `ended_at` stays, whether it came late or raced the end.
        # Another request with this number may have moved the row while this one wrote.
        advanced = row.last_batch == batch.batch - 1
        if advanced:
            row.last_batch = batch.batch
            row.step_count = record.last_step_id
            row.byte_count += n_bytes
            row.last_event_at = run.last_event_at = now
            if record.total_tokens is not None:
                row.total_tokens = record.total_tokens
            if record.estimated_cost_usd is not None:
                row.estimated_cost_usd = record.estimated_cost_usd
            elif priced is None or (batch.batch > 1 and row.estimated_cost_usd is None):
                # A session that stored batches before it had a figure stays empty.
                row.estimated_cost_usd = None
            else:
                added = (row.estimated_cost_usd or 0.0) + priced
                row.estimated_cost_usd = added if math.isfinite(added) else None
            row.metrics = fold(row.metrics, counts, batch.batch)
            if record.model_name is not None:
                row.model_name = record.model_name
            reopened = batch.reopen and run.ended_at is not None
            if batch.reopen:
                row.ended_at = run.ended_at = None
            elif run.ended_at is not None:
                _queue_run_save(db, place.owner_id, workflow_id, run.run_id)
            await db.flush()
            await notify_trace_run(
                db,
                run.run_id,
                session_ids=[row.session_id],
                workflow_id=workflow_id if reopened else None,
            )
        return BatchReceipt(
            run_id=run.run_id,
            session_id=row.session_id,
            stored=wrote and advanced,
            last_batch=row.last_batch,
            last_step_id=row.step_count,
            new_run=place.new_run,
        )


def _queue_run_save(
    session: AsyncSession, owner_id: str, workflow_id: UUID, run_id: UUID
) -> None:
    """Ask the control worker to write the ended run's ATIF folder and `run.json`."""
    session.add(
        GatewayCallWork(
            kind="workflow",
            subject=json.dumps(
                [owner_id, str(workflow_id), str(run_id)], ensure_ascii=False
            ),
        )
    )


async def _record_volume(
    session: AsyncSession, workflow_id: UUID, ended: Sequence[TraceSession]
) -> str | None:
    """Record the bytes each session took since its last end as one upload event
    (ADR-0048); returns the folder owner when looked up."""
    unmetered = [one for one in ended if one.byte_count > one.metered_bytes]
    if not unmetered:
        return None
    owner_id = await session.scalar(
        sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
    )
    if owner_id is None:
        return None
    for one in unmetered:
        n_bytes = one.byte_count - one.metered_bytes
        # A failed event leaves the count, so the session's next end tries it again.
        if await record_upload(
            session, owner_id, LocalTransfer.TRACE_PUSH, one.session_id, n_bytes
        ):
            one.metered_bytes = one.byte_count
    return owner_id
