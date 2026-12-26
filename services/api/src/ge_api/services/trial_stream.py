"""Resolve an authorized live-trial reference: a batch lane streams straight from
its bucket and the database (445); a local lane reads its own files while it
holds them and, once shipped (457), the database the same way a batch lane does."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, raiseload

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    Trial,
    ValidityGateRun,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkTask
from ge_api.services.authoring import AuthoringNotFound, get_draft
from ge_api.services.benchmark_access import (
    lineage_parent,
    organization_run,
    shared_job,
)
from ge_api.services.job_logs import (
    REMOTE_PHASE_LANES,
    credential_scrubber,
)
from ge_api.services.live_changes import HEARTBEAT_SECONDS
from ge_api.services.results import AGENT_TRIAL_NAME_KEY
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    LOCAL_SHIP_LANES,
    JobOutputReference,
    LaneOutputStorage,
    LaneOutputUnavailable,
    LiveRelayStore,
    job_output_reference,
    local_run_folder,
)
from ge_api.services.task_qa_commands import command_listener_available, command_wakes
from ge_api.services.transcript_projection import (
    projected_transcript,
    run_in_projection_slot,
)
from ge_api.services.trial_artifacts import (
    MAX_OUTPUT_ARCHIVE_BYTES,
    MAX_SOURCE_BYTES,
    open_job_trial,
    project_single_step_transcript,
    read_live_control,
    read_sealed_trajectory,
    resolve_job_trial,
)
from ge_api.services.visibility import (
    campaign_job,
    private_job,
    trial_evidence_allowed,
    viewer_owns,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_cli_core.scrubber import scrub_structure
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.live_relay import LiveRelayReader
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    TrajectoryAvailability,
    authoritative_trajectory_state,
    make_stream_ref,
    parse_step_records,
    parse_stream_ref,
    read_authoritative,
    read_meta,
    safe_trial_directory,
    steps_of,
)
from ge_core.ports.identity import IdentityUnavailable, Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

_TERMINAL_STATE = {
    RunStatus.SUCCEEDED: LiveStreamState.COMPLETE,
    RunStatus.FAILED: LiveStreamState.FAILED,
    RunStatus.CANCELLED: LiveStreamState.CANCELLED,
}


class _StoredSteps:
    """A finished trial's live steps replayed from its stored tree: every step
    on the first read, nothing after, so the stream then closes."""

    def __init__(self, steps: list[dict[str, Any]]) -> None:
        """Replay *steps*."""
        self._steps = steps

    async def steps(
        self, trial: str, *, after_sequence: int, after_step: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Every stored step past *after_step*, once."""
        if after_sequence:
            return [], after_sequence
        return [step for step in self._steps if step["step_id"] > after_step], 1

    async def meta(self, trial: str) -> LiveStreamMeta | None:
        """The stored meta is read once, at resolve."""
        return None


class _NothingPushed:
    """A finished batch trial with no live objects: no steps, only the document."""

    async def steps(
        self, trial: str, *, after_sequence: int, after_step: int
    ) -> tuple[list[dict[str, Any]], int]:
        return [], after_sequence

    async def meta(self, trial: str) -> LiveStreamMeta | None:
        return None


def _live_name_clause(trial_name: str) -> sa.ColumnElement[bool]:
    """The ingested trial a pushed name belongs to: its own name, or the agent
    trial name ingest recorded on the grader's trial (two-VM lane)."""
    return sa.or_(
        Trial.trial_name == trial_name,
        Trial.harbor_payload[AGENT_TRIAL_NAME_KEY].as_string() == trial_name,
    )


def _live_name(trial: Trial) -> str:
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    recorded = payload.get(AGENT_TRIAL_NAME_KEY)
    return recorded if isinstance(recorded, str) and recorded else trial.trial_name


@dataclass(slots=True)
class RelayTrialStream:
    """445: one trial's live stream, read from the bucket; no worker, no files."""

    #: None when nothing was pushed under a name this trial is known by.
    store: NamedObjectStore | None
    reader: LiveRelayReader | _NothingPushed | _StoredSteps
    #: The name the agent VM pushed under; on the two-VM lane not the ingested one.
    trial_name: str
    closed: bool = False

    async def close(self) -> None:
        """Idempotent: the generator and the response's background task both call."""
        if self.closed:
            return
        self.closed = True
        close = getattr(self.store, "close", None) if self.store is not None else None
        if close is not None:
            await close()


async def relay_stream_meta(
    session: AsyncSession, job_id: UUID, trial_name: str, pushed: LiveStreamMeta
) -> LiveStreamMeta:
    """What the VM pushed, finished by what only the database knows: the VM never
    sees the ingested trial id or the job's final status (the worker's seal did)."""
    # One column, fresh each poll: the row's relationships are not needed here.
    status = await session.scalar(
        sa.select(JobSubmission.status).where(JobSubmission.job_id == job_id)
    )
    trial_ids = list(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.job_id == job_id, _live_name_clause(trial_name)
            )
        )
    )
    update: dict[str, Any] = {}
    if len(trial_ids) == 1:
        update["trial_id"] = trial_ids[0]
    terminal = _TERMINAL_STATE.get(status) if status is not None else None
    if terminal is not None:
        update["state"] = terminal
    return pushed.model_copy(update=update) if update else pushed


@dataclass(frozen=True, slots=True)
class ResolvedTrialStream:
    #: None when the stream is read from the bucket (`relay`).
    """Where a trial's stream is read from, and its meta."""

    trial_dir: Path | None
    meta: LiveStreamMeta
    job_id: UUID
    draft_id: UUID | None
    task_id: UUID | None
    #: The platform's attempt classification, when the ingested trial has one (166).
    attempt_failure: dict[str, Any] | None = None
    relay: RelayTrialStream | None = None
    trial_name: str | None = None
    #: UUID references authorize the trial submitter; stream refs use the job owner.
    authorization_trial_id: UUID | None = None
    #: 457: the local lane's run folder, which the worker removes once it has shipped.
    run_folder: Path | None = None

    async def aclose(self) -> None:
        """Everything this reference holds: the bucket client of a relay stream."""
        if self.relay is not None:
            await self.relay.close()

    def authoritative_trajectory(self) -> dict[str, Any] | None:
        if self.trial_dir is None:
            return None
        return read_authoritative(self.trial_dir, stream_ref=self.meta.stream_ref)

    def authoritative_trajectory_state(
        self,
    ) -> tuple[TrajectoryAvailability, dict[str, Any] | None]:
        if self.trial_dir is None:
            return TrajectoryAvailability.ABSENT, None
        return authoritative_trajectory_state(
            self.trial_dir, stream_ref=self.meta.stream_ref
        )


async def _may_read_job_stream(
    session: AsyncSession,
    principal: Principal,
    job: JobSubmission,
    trial: Trial | None,
    trial_name: str,
) -> tuple[bool, UUID | None, UUID | None]:
    """Apply immutable execution privacy before ordinary or draft stream access."""
    if private_job(job) and job.submitted_by != principal.user_id:
        return False, None, None
    unreadable = await session.scalar(
        sa.select(Trial.trial_id)
        .where(
            Trial.job_id == job.job_id,
            _live_name_clause(trial_name),
            ~trial_evidence_allowed(principal),
        )
        .limit(1)
    )
    if unreadable is not None:
        return False, None, None
    gate_revision_id = await session.scalar(
        sa.select(ValidityGateRun.draft_revision_id).where(
            ValidityGateRun.job_id == job.job_id
        )
    )
    quality_revision_id = await session.scalar(
        sa.select(DraftQualityCheckRun.revision_id).where(
            DraftQualityCheckRun.job_id == job.job_id
        )
    )
    revision_ids = {
        revision_id
        for revision_id in (gate_revision_id, quality_revision_id)
        if revision_id is not None
    }
    if len(revision_ids) > 1:
        return False, None, None
    if revision_ids:
        revision_id = next(iter(revision_ids))
        draft_id = await session.scalar(
            sa.select(DraftRevision.draft_id).where(
                DraftRevision.revision_id == revision_id
            )
        )
        if draft_id is None:
            return False, None, None
        try:
            draft = await get_draft(session, principal, draft_id)
        except AuthoringNotFound:
            return False, None, None
        return True, draft_id, draft.base_task_id
    submitted_by = trial.submitted_by if trial is not None else job.submitted_by
    allowed = principal.is_admin or submitted_by == principal.user_id
    if not allowed:
        allowed = bool(
            await session.scalar(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id == job.job_id,
                    # Review finding shown invalid: a campaign's transcripts are public
                    # to signed-in users on purpose (plan R26), the join form says so
                    # before a launch, and live frames are scrubbed of credentials.
                    sa.or_(
                        shared_job(
                            principal,
                            JobSubmission.job_id,
                            candidate_job_ids=(job.job_id,),
                        ),
                        organization_run(
                            principal,
                            JobSubmission.job_id,
                            candidate_job_ids=(job.job_id,),
                        ),
                        campaign_job(JobSubmission.job_id),
                    ),
                )
            )
        )
    return allowed, None, job.task_id


async def may_continue_trial_stream(
    session: AsyncSession,
    principal: Principal,
    resolved: ResolvedTrialStream,
) -> bool:
    """Recheck mutable sharing and immutable execution privacy while streaming."""
    if resolved.draft_id is None:
        # Fresh row, still no collections: the privacy checks read only its columns.
        job = await session.get(
            JobSubmission,
            resolved.job_id,
            populate_existing=True,
            options=[raiseload("*")],
        )
        if job is None:
            return False
        trial = (
            await session.get(
                Trial, resolved.authorization_trial_id, populate_existing=True
            )
            if resolved.authorization_trial_id is not None
            else None
        )
        if resolved.authorization_trial_id is not None and trial is None:
            return False
        allowed, _, _ = await _may_read_job_stream(
            session, principal, job, trial, resolved.meta.trial_name
        )
        return allowed
    try:
        await get_draft(session, principal, resolved.draft_id)
    except AuthoringNotFound:
        return False
    return True


async def _task_subjects(session: AsyncSession, task_ids: set[UUID]) -> set[str]:
    """A task's hint subjects with those of the benchmarks that contain it: both gate
    who may read it (`visible_to`, `shared_task`, `public_benchmark`)."""
    if not task_ids:
        return set()
    benchmarks = await session.scalars(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id.in_(task_ids)
        )
    )
    return {f"task:{task}" for task in task_ids} | {
        f"benchmark:{benchmark}" for benchmark in benchmarks
    }


async def trial_stream_subjects(
    session: AsyncSession, principal: Principal, resolved: ResolvedTrialStream
) -> set[str]:
    """The authorization-hint subjects this stream's read rights rest on, in the
    vocabulary the `AUTH_TABLES` triggers emit (migration 51d4f9a07c32): the viewer,
    the draft and base task of a draft stream, or the job with the retry lineage that
    can grant it, those jobs' run groups and benchmarks, and their tasks. A superset
    is safe; a source with no trigger (campaigns, security approval) is not here
    because nothing would announce it, and the check before each delivery covers it."""
    subjects = {f"user:{principal.user_id}"}
    if resolved.draft_id is not None:
        subjects.add(f"draft:{resolved.draft_id}")
        return subjects | await _task_subjects(
            session, {resolved.task_id} if resolved.task_id else set()
        )
    seed = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .where(JobSubmission.job_id == resolved.job_id)
        .cte("lineage", recursive=True)
    )
    child, parent, source_trial = (
        aliased(JobSubmission),
        aliased(JobSubmission),
        aliased(Trial),
    )
    # The ancestors `shared_job` descends from: a retry, an agent source or a trial.
    lineage = seed.union(
        sa.select(parent.job_id, parent.task_id)
        .select_from(seed)
        .join(child, child.job_id == seed.c.job_id)
        .outerjoin(source_trial, source_trial.trial_id == child.retry_of_trial_id)
        .join(parent, lineage_parent(child, parent, source_trial))
    )
    chain = (
        await session.execute(sa.select(lineage.c.job_id, lineage.c.task_id))
    ).all()
    jobs = {row.job_id for row in chain}
    groups = set(
        await session.scalars(
            sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id.in_(jobs))
        )
    ) | set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.group_id).where(
                RunGroupAttemptExecution.job_id.in_(jobs)
            )
        )
    )
    benchmarks = await session.scalars(
        sa.select(RunGroup.custom_benchmark_id).where(
            RunGroup.group_id.in_(groups), RunGroup.custom_benchmark_id.is_not(None)
        )
    )
    trials = await session.scalars(
        sa.select(Trial.trial_id).where(Trial.job_id == resolved.job_id)
    )
    subjects |= {f"job:{job}" for job in jobs} | {f"trial:{trial}" for trial in trials}
    subjects |= {f"group:{group}" for group in groups}
    subjects |= {f"benchmark:{benchmark}" for benchmark in benchmarks}
    return subjects | await _task_subjects(
        session, {row.task_id for row in chain if row.task_id is not None}
    )


@dataclass(slots=True)
class TrialStreamWakes:
    """One open trial stream's data, hint and shutdown waits, plus quiet heartbeats.
    Callers clear `data` and take hints before each read so mid-read notices survive."""

    request: Request
    key: UUID
    data: asyncio.Event
    hint: asyncio.Event
    shutdown: asyncio.Event | None = None
    last_sent_at: float = field(default_factory=monotonic)

    def identify(self, subjects: set[str]) -> None:
        """Scope this stream's hints to *subjects*; until then it hears every hint."""
        command_wakes.identify(self.key, subjects)

    def take_hint(self) -> bool:
        """Whether a hint or a listener resync fired since the last call."""
        fired = self.hint.is_set()
        self.hint.clear()
        return fired

    def listening(self) -> bool:
        """Whether committed changes can still reach this stream."""
        return command_listener_available(self.request)

    def shutting_down(self) -> bool:
        """Whether the API server has started shutting down open streams."""
        return self.shutdown is not None and self.shutdown.is_set()

    def _woken(self, also: tuple[asyncio.Future[Any], ...]) -> bool:
        """Whether any wake event, shutdown, or extra future is already ready."""
        return (
            self.data.is_set()
            or self.hint.is_set()
            or self.shutting_down()
            or any(future.done() for future in also)
        )

    async def until_woken(
        self, *also: asyncio.Future[Any], timeout: float | None = None
    ) -> bool:
        """Wait for data, a hint, shutdown, or *also*; False means *timeout* elapsed."""
        events = (self.data, self.hint) + (
            (self.shutdown,) if self.shutdown is not None else ()
        )
        waits = [asyncio.ensure_future(event.wait()) for event in events]
        try:
            # polling-allowed: lease-expiry TrialStreamWakes.until_woken keepalive wait
            done, _ = await asyncio.wait(
                [*waits, *also],
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            return bool(done)
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def keepalive(self, *also: asyncio.Future[Any]) -> AsyncIterator[str]:
        """Wait until woken, yielding `: heartbeat` every `HEARTBEAT_SECONDS`."""
        while True:
            if self.shutting_down() or await self.request.is_disconnected():
                return
            remaining = HEARTBEAT_SECONDS - (monotonic() - self.last_sent_at)
            if remaining <= 0:
                self.last_sent_at = monotonic()
                yield ": heartbeat\n\n"
                continue
            if self._woken(also):
                return
            if await self.until_woken(*also, timeout=remaining):
                return
            if self._woken(also) or await self.request.is_disconnected():
                return
            self.last_sent_at = monotonic()
            yield ": heartbeat\n\n"


async def reauthenticate_stream(
    identity: Any, headers: dict[str, str], user_id: str
) -> Principal | None:
    """Revalidate saved stream headers for *user_id*; None closes on refusal."""
    authenticate = (
        getattr(identity, "authenticate_for_stream", None) or identity.authenticate
    )
    try:
        current = await authenticate(headers)
    except IdentityUnavailable:
        return None
    if current is None or current.user_id != user_id:
        return None
    return current


@contextmanager
def open_trial_stream_wakes(
    request: Request, data_subjects: Iterable[str]
) -> Iterator[TrialStreamWakes]:
    """Subscribe before the first read: *data_subjects* on the worker channels, and the
    command channel's hints under a key of this stream's own."""
    key = uuid4()
    shutdown = getattr(request.app.state, "stream_shutdown", None)
    with (
        worker_wakes.subscription(data_subjects) as data,
        command_wakes.subscribe(key) as hint,
    ):
        yield TrialStreamWakes(request, key, data, hint, shutdown=shutdown)


def _local_output_present(job: JobSubmission) -> bool:
    """457: whether this host still holds the local lane's run folder."""
    folder = local_run_folder(job)
    return folder is not None and folder.is_dir()


async def _open_relay(
    live_relay_store: LiveRelayStore | None, job: JobSubmission, trial_name: str
) -> tuple[RelayTrialStream, LiveStreamMeta] | None:
    """445: a batch lane's stream is in its bucket. None when the lane has no relay
    or nothing was pushed for this trial; the shipped tree answers then."""
    if live_relay_store is None or job.environment not in REMOTE_PHASE_LANES:
        return None
    store = await live_relay_store(job, LIVE_RELAY_PHASE)
    if store is None:
        return None
    relay = RelayTrialStream(
        store,
        LiveRelayReader(store, job_id=job.job_id, phase=LIVE_RELAY_PHASE),
        trial_name,
    )
    try:
        pushed = await relay.reader.meta(trial_name)
    except BaseException:
        await relay.close()
        raise
    if pushed is None:
        await relay.close()
        return None
    return relay, pushed


async def relay_final_trajectory(
    session: AsyncSession,
    resolved: ResolvedTrialStream,
    *,
    secrets: SecretStore,
    trial_id: UUID | None = None,
    **output_lease: Any,
) -> tuple[TrajectoryAvailability, dict[str, Any] | None, Any]:
    """445: the VM never seals, so a finished batch trial's trajectory is its slice
    of the shipped tree, scrubbed here exactly; plus its re-fold when oversized."""
    # Reloaded whole: the scrubber walks the row's eager relationships.
    job = await session.get(JobSubmission, resolved.job_id, populate_existing=True)
    if job is None or resolved.trial_name is None:
        return TrajectoryAvailability.ABSENT, None, None
    try:
        scrubber, _fingerprint = await credential_scrubber(session, secrets, job)
    except Exception:  # noqa: BLE001 -- no exact scrub, no document
        logger.warning(
            "final trajectory withheld for job %s: no exact scrubber",
            resolved.job_id,
            exc_info=True,
        )
        return TrajectoryAvailability.REFUSED, None, None
    # The ingested trial lives in the finished (grader) tree under its own name; a
    # trial never ingested exists only in the agent tree, under the pushed name.
    ingested = await session.get(Trial, trial_id) if trial_id is not None else None
    name = ingested.trial_name if ingested is not None else resolved.trial_name
    try:
        artifacts = await resolve_job_trial(
            session,
            job,
            # Only download names read the id; a never-ingested trial has none.
            trial_id=ingested.trial_id if ingested is not None else resolved.job_id,
            trial_name=name,
            agent_name=resolved.meta.agent_name,
            phases=None if ingested is not None else (LIVE_RELAY_PHASE,),
            before_io=session.close,
            **output_lease,
        )
    except LaneOutputUnavailable:
        return TrajectoryAvailability.REFUSED, None, None
    except (OSError, ValueError):
        return TrajectoryAvailability.ABSENT, None, None
    if artifacts is None:
        return TrajectoryAvailability.ABSENT, None, None

    def read() -> tuple[TrajectoryAvailability, dict[str, Any] | None]:
        """The final document and its availability. Blocking."""
        source = read_sealed_trajectory(
            artifacts, stream_ref=make_stream_ref(resolved.job_id, name)
        )
        if source is None:
            return TrajectoryAvailability.ABSENT, None
        try:
            scrubbed = scrub_structure(source, scrubber)
        except Exception:  # noqa: BLE001 -- an unscrubbed document never leaves
            return TrajectoryAvailability.REFUSED, None
        if not isinstance(scrubbed, dict):
            return TrajectoryAvailability.REFUSED, None
        return TrajectoryAvailability.PRESENT, scrubbed

    agent_name = resolved.meta.agent_name
    try:
        await session.close()
        availability, scrubbed = await run_in_projection_slot(read)
        if scrubbed is None:
            return availability, None, None
        # 181: the stored row once the trial has one; projected and kept otherwise.
        projected = await projected_transcript(
            session,
            ingested.trial_id if ingested is not None else None,
            agent_name,
            lambda: project_single_step_transcript(
                artifacts.trial_dir, agent_name, artifacts.tree
            ),
            scrubber,
        )
        await session.commit()
        return availability, scrubbed, projected
    finally:
        await artifacts.aclose()


async def resolve_trial_stream(
    session: AsyncSession,
    principal: Principal,
    reference: str,
    *,
    storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    live_relay_store: LiveRelayStore | None = None,
) -> ResolvedTrialStream | None:
    """Resolve a live reference or ingested UUID without revealing ownership."""
    requested_trial_id: UUID | None = None
    trial: Trial | None = None
    try:
        job_id, trial_name = parse_stream_ref(reference)
    except ValueError:
        try:
            trial_id = UUID(reference)
        except ValueError:
            return None
        requested_trial_id = trial_id
        trial = await session.get(Trial, trial_id)
        if trial is None or trial.job_id is None:
            return None
        job_id, trial_name = trial.job_id, _live_name(trial)

    # No stream step reads a job collection, so none is loaded; each load costs a query.
    job = await session.get(JobSubmission, job_id, options=[raiseload("*")])
    if job is None or job.output_dir is None:
        return None
    authorized, draft_id, task_id = await _may_read_job_stream(
        session, principal, job, trial, trial_name
    )
    if not authorized:
        return None

    opened = await _open_relay(live_relay_store, job, trial_name)
    if opened is not None:
        relay, pushed = opened
        relayed = await relay_stream_meta(session, job_id, trial_name, pushed)
        if pushed.stream_ref != make_stream_ref(job_id, trial_name) or (
            requested_trial_id is not None and relayed.trial_id != requested_trial_id
        ):
            await relay.close()
            return None
        if trial is None and relayed.trial_id is not None:
            trial = await session.get(Trial, relayed.trial_id)
        return ResolvedTrialStream(
            trial_dir=None,
            meta=relayed,
            job_id=job_id,
            draft_id=draft_id,
            task_id=task_id,
            authorization_trial_id=requested_trial_id,
            attempt_failure=_attempt_failure(trial, principal),
            relay=relay,
            trial_name=trial_name,
        )
    over = job.status in _TERMINAL_STATE
    remote = live_relay_store is not None and job.environment in REMOTE_PHASE_LANES
    shipped = (
        over and job.environment in LOCAL_SHIP_LANES and not _local_output_present(job)
    )
    if (shipped or (over and remote)) and trial is None:
        trial = await _trial_named(session, job_id, trial_name)
    if over and remote and trial is not None:
        # 445: a batch bucket with nothing pushed under this name has nothing live
        # left to read. The database is the state.
        return _finished_from_database(
            job, trial, principal, draft_id, task_id, requested_trial_id
        )

    located = await job_output_reference(
        session,
        job,
        default_storage=storage,
        lane_output_storage=lane_output_storage,
        trial_name=trial_name,
        trace_file_cap=MAX_SOURCE_BYTES,
        output_file_cap=MAX_OUTPUT_ARCHIVE_BYTES,
    )
    if located is not None and located.local is None:
        # Live files are only ever watched where their writer runs; a stored
        # tree's finished stream is replayed from the tree once.
        trial = trial or await _trial_named(session, job_id, trial_name)
        try:
            replayed = await _stored_stream(
                session, located, job_id, trial_name, trial, requested_trial_id
            )
        except LaneOutputUnavailable:
            if trial is None or not shipped:
                raise
            replayed = None  # 457: a shipped run still ends from its row
        if replayed is not None:
            return ResolvedTrialStream(
                trial_dir=None,
                meta=replayed[0],
                job_id=job_id,
                draft_id=draft_id,
                task_id=task_id,
                authorization_trial_id=requested_trial_id,
                attempt_failure=_attempt_failure(trial, principal),
                relay=RelayTrialStream(None, _StoredSteps(replayed[1]), trial_name),
                trial_name=trial_name,
            )
        if trial is None:
            return None
        return _finished_from_database(
            job, trial, principal, draft_id, task_id, requested_trial_id
        )
    if shipped and trial is not None:
        # 457: the folder went and no stored copy is left. The database is the state.
        return _finished_from_database(
            job, trial, principal, draft_id, task_id, requested_trial_id
        )
    if located is None or located.local is None:
        return None
    try:
        trial_dir = safe_trial_directory(located.local, trial_name)
    except (OSError, ValueError):
        return None
    # Only the `meta.json` content read goes to a thread; the folder checks before it
    # (`is_dir`, `is_file`, `resolve`) are metadata calls and stay inline.
    meta = await asyncio.to_thread(read_meta, trial_dir)
    if (
        meta is None
        or meta.stream_ref != make_stream_ref(job_id, trial_name)
        or (requested_trial_id is not None and meta.trial_id != requested_trial_id)
    ):
        return None
    if trial is None and meta.trial_id is not None:
        trial = await session.get(Trial, meta.trial_id)
    return ResolvedTrialStream(
        trial_dir=trial_dir,
        meta=meta,
        job_id=job_id,
        draft_id=draft_id,
        task_id=task_id,
        authorization_trial_id=requested_trial_id,
        attempt_failure=_attempt_failure(trial, principal),
        run_folder=local_run_folder(job),
    )


async def _stored_stream(
    session: AsyncSession,
    located: JobOutputReference,
    job_id: UUID,
    trial_name: str,
    trial: Trial | None,
    requested_trial_id: UUID | None,
) -> tuple[LiveStreamMeta, list[dict[str, Any]]] | None:
    """The stored tree's `.ge-live` meta and steps for this stream, when they
    name it; None when the tree holds no stream bound to it."""
    artifacts = await open_job_trial(
        located,
        trial_id=trial.trial_id if trial is not None else job_id,
        trial_name=trial_name,
        agent_name=trial.agent_name if trial is not None else "",
        before_io=session.close,
    )
    if artifacts is None:
        return None

    def read() -> tuple[LiveStreamMeta, list[dict[str, Any]]] | None:
        """The stored meta and steps when they name this stream. Blocking."""
        raw = read_live_control(artifacts, "meta.json")
        if raw is None:
            return None
        try:
            meta = LiveStreamMeta.model_validate_json(raw)
        except ValueError:
            return None
        if (
            meta.stream_ref != make_stream_ref(job_id, trial_name)
            or meta.trial_name != trial_name
            or (requested_trial_id is not None and meta.trial_id != requested_trial_id)
        ):
            return None
        # Review (layer 3): steps are read whole under LIVE_CONTROL_CAPS (64 MiB), as
        # main read them from disk, a capped read Q-SN1 allows; the close re-resolves
        # because a never-ingested trial's final document is in the agent phase,
        # not this tree (relay_final_trajectory).
        steps = read_live_control(artifacts, "steps.jsonl") or b""
        return meta, steps_of(parse_step_records(steps))

    try:
        return await asyncio.to_thread(read)
    finally:
        await artifacts.aclose()


async def _trial_named(
    session: AsyncSession, job_id: UUID, trial_name: str
) -> Trial | None:
    """A stream-ref reference never looks up the trial row; an ingested trial
    has one by job id and name regardless."""
    return await session.scalar(
        sa.select(Trial).where(Trial.job_id == job_id, Trial.trial_name == trial_name)
    )


def _finished_from_database(
    job: JobSubmission,
    trial: Trial,
    principal: Principal,
    draft_id: UUID | None,
    task_id: UUID | None,
    authorization_trial_id: UUID | None,
) -> ResolvedTrialStream | None:
    """A stream that closes at once from the trial row: nothing live is left."""
    state = _TERMINAL_STATE.get(job.status)
    if state is None:
        return None
    return ResolvedTrialStream(
        trial_dir=None,
        meta=LiveStreamMeta(
            stream_ref=make_stream_ref(job.job_id, trial.trial_name),
            trial_name=trial.trial_name,
            agent_name=trial.agent_name or "",
            state=state,
            trial_id=trial.trial_id,
        ),
        job_id=job.job_id,
        draft_id=draft_id,
        task_id=task_id,
        authorization_trial_id=authorization_trial_id,
        attempt_failure=_attempt_failure(trial, principal),
        relay=RelayTrialStream(None, _NothingPushed(), trial.trial_name),
        trial_name=trial.trial_name,
    )


async def current_attempt_failure(
    session: AsyncSession, trial_id: UUID, principal: Principal
) -> dict[str, Any] | None:
    """Re-read the attempt failure fresh: ingest can commit after resolve (166)."""
    trial = await session.get(Trial, trial_id)
    return _attempt_failure(trial, principal)


def _attempt_failure(
    trial: Trial | None, principal: Principal
) -> dict[str, Any] | None:
    """A failed attempt streams as `failed`, never as `complete` (166); its bounded
    detail stays the owner's, as on the trial read."""
    if trial is None or not isinstance(trial.harbor_payload, dict):
        return None
    if trial.harbor_payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return None
    failure = trial.harbor_payload.get(ATTEMPT_FAILURE_KEY)
    view = dict(failure) if isinstance(failure, dict) else {"code": "failed"}
    if not viewer_owns(trial, principal):
        view.pop("message", None)
    return view
