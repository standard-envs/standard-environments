"""Trials: list, detail, rewards (SPEC 7.1 category A, read side).

Everything here reads what the worker ingested. Nothing in this module computes
a score, aggregates a reward, or derives pass@k -- Harbor does all three inside
a run, and doing any of it here is how our numbers start disagreeing with the
ones a customer reads out of `harbor` directly (D11, SPEC 8.7).

The one place we go beyond passthrough is `min_reward` / `max_reward`, and that
is a *filter* over `trial_rewards`, not a computation: the rows exist precisely
because a reward map inside jsonb cannot be queried across trials.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import anyio
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.types import Receive, Scope, Send
from watchfiles import Change, awatch
from watchfiles.main import FileChange

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import (
    ADDITIONAL_GRADING,
    JobSubmission,
    Task,
    Trial,
    TrialAnalysis,
    TrialOutcome,
    TrialReward,
    UserCredential,
)
from ge_api.deps import (
    ApiConfig,
    ArtifactStorage,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    LaneOutputs,
    LiveRelays,
    ModelCatalogs,
    OriginalArtifactStorage,
    Storage,
)
from ge_api.performance import measure_stage, record_artifact_list_request
from ge_api.schemas import (
    GradingRetryRead,
    GradingRetryRequest,
    Page,
    TrialAnalysisRead,
    TrialAnalysisReadiness,
    TrialAnalyzeRequest,
    TrialCriterionResultRead,
    TrialDetail,
    TrialGradingRead,
    TrialHumanReviewRead,
    TrialRead,
    TrialRewardRead,
    TrialRewardsRead,
    UserCredentialRead,
)
from ge_api.services import transcript_projection
from ge_api.services.analyses import readable_history_jobs, target_spec
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    credential_health,
    unusable_reason,
)
from ge_api.services.grading_declaration import read_declared_grading_type
from ge_api.services.human_review_results import trial_preferences, trial_review
from ge_api.services.imported_runs import run_version
from ge_api.services.job_logs import run_scrubber
from ge_api.services.jobs import (
    JobSubmissionRefused,
    judge_selectors_for_jobs,
    retry_grading_job,
)
from ge_api.services.local_transfer import (
    PAYMENT_REQUIRED,
    LocalTransfer,
    paid_download,
)
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.retained_grading import (
    RetainedGradingRead,
    normalize_retained_grading,
)
from ge_api.services.run_group_lanes import remote_lane_reasons
from ge_api.services.run_group_visibility import bound_ids, bound_rows, viewer_rows
from ge_api.services.run_outputs import (
    LaneOutputStorage,
    LaneOutputUnavailable,
    LiveRelayStore,
)
from ge_api.services.run_visibility import family_task_ids, family_versions
from ge_api.services.runs import trial_reward_summaries
from ge_api.services.sandbox import version_admission
from ge_api.services.task_access import QueryViewer
from ge_api.services.task_qa_commands import command_listener_available
from ge_api.services.task_tree import (
    TaskTreeError,
    read_manifest_file,
    read_visible_task_manifest,
)
from ge_api.services.transcript_projection import projected_transcript
from ge_api.services.transfer_metering import MeteredStreamingResponse, TransferMeta
from ge_api.services.trial_analysis import (
    TrialAnalysisRefused,
    enqueue_trial_analysis,
    retain_analysis_markdown,
    trial_analysis_readiness,
)
from ge_api.services.trial_artifacts import (
    AGENT_PHASE,
    ArtifactDownload,
    ProjectedTranscriptRead,
    ResolvedTrialArtifacts,
    RunCredentialsUnmaskable,
    RunFolderTooLarge,
    TrialArtifactContent,
    TrialArtifactRead,
    TrialBuildLogRead,
    TrialFileContent,
    TrialFileListing,
    TrialOutputMemberContent,
    artifact_page,
    build_logs,
    list_grading_reports,
    list_run_files,
    open_artifact_download,
    open_output_member_download,
    open_run_file_download,
    open_run_folder_archive,
    owned_run_folder_trial,
    project_single_step_transcript,
    projection_eligible,
    read_artifact,
    read_output_member,
    read_run_file,
    resolve_trial_artifacts,
    trial_traces_visible_to,
)
from ge_api.services.trial_gradings import trial_gradings
from ge_api.services.trial_projection import (
    apply_trial_grade_summary,
    leaderboard_counted_trial_ids,
    load_trial_detail,
    trial_read,
    visible_trial,
)
from ge_api.services.trial_stream import (
    RelayTrialStream,
    ResolvedTrialStream,
    TrialStreamWakes,
    current_attempt_failure,
    may_continue_trial_stream,
    open_trial_stream_wakes,
    reauthenticate_stream,
    relay_final_trajectory,
    relay_stream_meta,
    resolve_trial_stream,
    trial_stream_subjects,
)
from ge_api.services.visibility import job_readable_to, trial_visible_to, visible_to
from ge_core.adapters.factory import Services
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS, companion_path
from ge_core.live_relay import relay_subject
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    TrajectoryAvailability,
    live_directory,
    read_meta,
    read_steps,
)
from ge_core.models.credential import RUNNABLE_HEALTH, credential_source_for
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

router = APIRouter(prefix="/trials", tags=["trials"])
logger = logging.getLogger(__name__)

#: #2281: the run folder routes' tree choice; any value but `agent` is a 422.
RunFolderPhase = Annotated[str | None, Query(pattern=f"^{re.escape(AGENT_PHASE)}$")]
#: Opt-in, so a reader that knows no `task-log` trace never meets one (STA-1624).
TaskLogAsked = Annotated[
    bool,
    Query(
        description="Include the log the task names with `[metadata.ge] live_log`, "
        "as a `task-log` trace"
    ),
]


async def _analysis_read(
    session: DbSession, analysis: TrialAnalysis, *, job: JobSubmission | None = None
) -> TrialAnalysisRead:
    """Serialize an attempt with its page-loaded job when available."""
    if job is None:
        job = await session.get(JobSubmission, analysis.job_id)
    if job is None:
        raise HTTPException(status_code=409, detail="analysis lost its durable job")
    return TrialAnalysisRead(
        job_id=analysis.job_id,
        source_trial_id=analysis.source_trial_id,
        status=str(job.status),
        agent=analysis.agent,
        model=analysis.model,
        created_at=analysis.created_at,
        result_recorded_at=analysis.result_recorded_at,
        report_available=analysis.report is not None,
        report=analysis.report,
        error=analysis.error or job.last_error,
    )


def _fold_into(trajectory: dict[str, Any], projected: Any) -> dict[str, Any]:
    """The sealed document, or its structured re-fold (181) when it is one
    agent step of any size."""
    # Both inputs are already scrubbed: `publish_terminal` writes the `.ge-live`
    # trajectory through `scrub_structure`, and `project_single_step_transcript` scrubs
    # every folded step and field before it is stored or returned.
    if projected is None:
        return trajectory
    folded = projected.model_dump(mode="json")
    # Top-level metadata stays authoritative; empty sealed agent fields defer to fold
    agent = trajectory.get("agent")
    sealed_agent = {
        key: value
        for key, value in (agent if isinstance(agent, dict) else {}).items()
        if value not in (None, {}, "")
    }
    return {
        **trajectory,
        "schema_version": folded["schema_version"],
        "agent": {**folded["agent"], **sealed_agent},
        "steps": folded["steps"],
    }


async def _authoritative_or_projected_trajectory(
    resolved: ResolvedTrialStream,
    trial_dir: Path,
    stream_sessionmaker: Any,
    secrets: SecretStore,
) -> tuple[dict[str, Any] | None, TrajectoryAvailability]:
    """The sealed trajectory or its re-fold (the stored row once the trial has
    one), plus whether a `None` result means absent (419) or refused."""
    availability, trajectory = await asyncio.to_thread(
        resolved.authoritative_trajectory_state
    )
    if trajectory is None:
        return None, availability
    agent_name = resolved.meta.agent_name
    async with stream_sessionmaker() as projection_session:
        scrubber = await run_scrubber(
            projection_session,
            secrets,
            resolved.job_id,
            before_io=projection_session.close,
        )
        if scrubber is None:
            # No exact scrub, no fold: the sealed document alone is shown.
            return trajectory, availability
        projected = await projected_transcript(
            projection_session,
            resolved.meta.trial_id,
            agent_name,
            lambda: project_single_step_transcript(trial_dir, agent_name),
            scrubber,
        )
        await projection_session.commit()
    return _fold_into(trajectory, projected), availability


_CLOSING_STATES = frozenset(
    {LiveStreamState.COMPLETE, LiveStreamState.FAILED, LiveStreamState.CANCELLED}
)


async def _closing_failure(
    meta: LiveStreamMeta,
    resolved: ResolvedTrialStream,
    stream_sessionmaker: Any,
    principal: Principal,
) -> dict[str, Any] | None:
    """166: ingest can commit after resolve, so a frozen attempt_failure would
    miss the failure; re-read it once the trial id is known."""
    if meta.state is not LiveStreamState.COMPLETE or meta.trial_id is None:
        return resolved.attempt_failure
    async with stream_sessionmaker() as attempt_session:
        return await current_attempt_failure(attempt_session, meta.trial_id, principal)


def _closing_events(
    meta: LiveStreamMeta,
    trajectory: dict[str, Any] | None,
    availability: TrajectoryAvailability,
    failure: dict[str, Any] | None,
) -> list[str]:
    """The event that ends a stream; one shape for the file and the bucket path."""
    if meta.state is not LiveStreamState.COMPLETE:
        payload = _public_meta(meta)
        if trajectory is not None:
            payload["trajectory"] = trajectory
        return [_sse(meta.state.value, payload)]
    # 419: an absent (never-written) trajectory is not a refusal; it falls to
    # the attempt-failure check below.
    if trajectory is None and availability is TrajectoryAvailability.REFUSED:
        return [
            _sse(
                "failed",
                {"state": "failed", "detail": "authoritative trajectory unavailable"},
            )
        ]
    trial_id = str(meta.trial_id) if meta.trial_id else None
    if failure is not None:
        return [
            _sse(
                "failed",
                {
                    "state": "failed",
                    "detail": failure.get("message")
                    or failure.get("code")
                    or "attempt failed",
                    "attempt_failure": failure,
                    "trial_id": trial_id,
                    "trajectory": trajectory,
                },
            )
        ]
    return [
        _sse(
            "complete",
            {"state": "complete", "trial_id": trial_id, "trajectory": trajectory},
        )
    ]


async def _shipped_closing_events(
    stream_sessionmaker: Any,
    principal: Principal,
    reference: str,
    live_relay_store: LiveRelayStore | None,
    output_lease: dict[str, Any],
) -> list[str] | None:
    """457: a local lane's folder can go between one poll and the next; if the
    job really is terminal, close from the database rather than fail the
    stream. None when it is not (a genuinely unavailable preview)."""
    async with stream_sessionmaker() as fallback_session:
        refallback = await resolve_trial_stream(
            fallback_session,
            principal,
            reference,
            live_relay_store=live_relay_store,
            **output_lease,
        )
    if refallback is None or refallback.trial_dir is not None:
        return None
    async with stream_sessionmaker() as meta_session:
        # The stored meta may predate the end, which the job's row always holds.
        meta = await relay_stream_meta(
            meta_session,
            refallback.job_id,
            refallback.meta.trial_name,
            refallback.meta,
        )
    failure = await _closing_failure(meta, refallback, stream_sessionmaker, principal)
    return _closing_events(meta, None, TrajectoryAvailability.ABSENT, failure)


class EventStreamResponse(StreamingResponse):
    media_type = "text/event-stream"


@router.get(
    "/{trial_id}/stream",
    summary="Live ATIF trajectory preview",
    response_class=EventStreamResponse,
)
async def stream_trial(
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    lane_outputs: LaneOutputs,
    live_relays: LiveRelays,
    trial_id: str,
) -> StreamingResponse:
    """Stream normalized preview steps, then the final ATIF document: a batch
    lane's from its bucket (445), a local lane's from the worker's files while
    it holds them and, once shipped (457), from the database like a batch lane."""
    if not command_listener_available(request):
        # Revocation reaches an open stream through the shared listener: with it down a
        # new stream is refused before any read, and the browser retries with backoff.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Command listener reconnecting",
        )
    output_lease: dict[str, Any] = {
        "storage": artifact_storage,
        "lane_output_storage": lane_outputs,
    }
    try:
        resolved = await resolve_trial_stream(
            session, principal, trial_id, live_relay_store=live_relays, **output_lease
        )
    except LaneOutputUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    # Authorization is complete and the generator reads bounded scrubbed files.
    # Release the database connection before a potentially long-lived stream.
    await session.close()
    stream_sessionmaker = (
        getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    )
    headers = dict(request.headers)
    try:
        cursor = max(int(request.headers.get("last-event-id", "0")), 0)
    except ValueError:
        cursor = 0

    async def reauthorize(wakes: TrialStreamWakes | None = None) -> Principal | None:
        """Recheck the caller's sign-in and trial access; None closes the stream."""
        current = await reauthenticate_stream(
            services.identity, headers, principal.user_id
        )
        if current is None:
            return None
        async with stream_sessionmaker() as authorization_session:
            allowed = await may_continue_trial_stream(
                authorization_session, current, resolved
            )
            if allowed and wakes is not None:
                wakes.identify(
                    await trial_stream_subjects(
                        authorization_session, current, resolved
                    )
                )
            return current if allowed else None

    async def relay_events(relay: RelayTrialStream):
        """445: bucket batches become `step` events; the database says when the
        trial is over, and the shipped tree supplies the final document. The stream
        waits for a relay-object notice, a job notice or an authorization hint; it
        authorizes at connect, on a hint, and before anything it sends."""
        nonlocal cursor
        sequence = 0
        degraded_announced = False
        previous_meta: LiveStreamMeta | None = None
        meta = resolved.meta
        current_principal: Principal | None = None
        revalidate = True
        subjects = (
            relay_subject(resolved.job_id, relay.trial_name),
            f"job:{resolved.job_id}",
        )
        try:
            with open_trial_stream_wakes(request, subjects) as wakes:
                while True:
                    # Cleared first, so a notice that lands during the reads survives.
                    wakes.data.clear()
                    revalidate = wakes.take_hint() or revalidate
                    pushed = await relay.reader.meta(relay.trial_name)
                    async with stream_sessionmaker() as meta_session:
                        meta = await relay_stream_meta(
                            meta_session,
                            resolved.job_id,
                            relay.trial_name,
                            pushed or meta,
                        )
                    steps, reached = await relay.reader.steps(
                        relay.trial_name, after_sequence=sequence, after_step=cursor
                    )
                    # One read is a capped page: more may be waiting right behind it.
                    advanced, sequence = reached > sequence, reached
                    stalled_at = getattr(relay.reader, "stalled_at", None)
                    if stalled_at is not None and meta.state is LiveStreamState.RUNNING:
                        # Review finding 4: a wedged preview is not a quiet one.
                        meta = meta.model_copy(
                            update={
                                "state": LiveStreamState.DEGRADED,
                                "detail": f"live preview is waiting on {stalled_at}",
                            }
                        )
                    restarted = bool(getattr(relay.reader, "restarted", False))
                    closing = meta.state in _CLOSING_STATES and not advanced
                    if (
                        revalidate
                        or steps
                        or restarted
                        or closing
                        or meta != previous_meta
                    ):
                        current_principal = await reauthorize(
                            wakes if revalidate else None
                        )
                        if current_principal is None:
                            return
                        revalidate = False
                    if restarted:
                        # 448: a retried VM starts over at step 1; ids at or below
                        # the viewer's cursor are an error until it is told to reset.
                        cursor = 0
                        yield _sse("reset", {"reason": "execution_restarted"})
                    for step in steps:
                        cursor = step["step_id"]
                        yield _sse("step", step, event_id=cursor)
                    if meta != previous_meta:
                        yield _sse("state", _public_meta(meta))
                        previous_meta = meta
                    if meta.state is LiveStreamState.UNSUPPORTED:
                        yield _sse(meta.state.value, _public_meta(meta))
                        return
                    if meta.state is not LiveStreamState.DEGRADED:
                        degraded_announced = False
                    elif not degraded_announced:
                        yield _sse(meta.state.value, _public_meta(meta))
                        degraded_announced = True
                    if closing:
                        async with stream_sessionmaker() as closing_session:
                            (
                                availability,
                                trajectory,
                                projected,
                            ) = await relay_final_trajectory(
                                closing_session,
                                resolved,
                                secrets=services.secrets,
                                trial_id=meta.trial_id,
                                **output_lease,
                            )
                        document = (
                            _fold_into(trajectory, projected)
                            if trajectory is not None
                            else None
                        )
                        assert current_principal is not None
                        failure = await _closing_failure(
                            meta, resolved, stream_sessionmaker, current_principal
                        )
                        for closing_event in _closing_events(
                            meta, document, availability, failure
                        ):
                            yield closing_event
                        return
                    if await request.is_disconnected() or wakes.shutting_down():
                        return
                    if not wakes.listening():
                        # The listener dropped: this pass authorized once, now close.
                        return
                    if not advanced:
                        async for frame in wakes.keepalive():
                            yield frame
                        if await request.is_disconnected() or wakes.shutting_down():
                            return
        finally:
            await relay.close()

    async def unleased_events(trial_dir: Path):
        """Events from a trial dir on this host, until it is sealed. The native watch
        and the job's own notices both wake it; it authorizes like the relay stream."""
        nonlocal cursor
        degraded_announced = False
        stop_watch = asyncio.Event()
        watcher = _trial_folder_watch(trial_dir, resolved.run_folder, stop_watch)
        next_change = asyncio.create_task(anext(watcher))

        try:
            with open_trial_stream_wakes(request, (f"job:{resolved.job_id}",)) as wakes:
                await asyncio.sleep(0)
                initial_snapshot = await asyncio.to_thread(read_meta, trial_dir)
                if initial_snapshot is None:
                    fallback_events = await _shipped_closing_events(
                        stream_sessionmaker,
                        principal,
                        trial_id,
                        live_relays,
                        output_lease,
                    )
                    if fallback_events is None:
                        yield _sse(
                            "failed",
                            {"state": "failed", "detail": "live preview unavailable"},
                        )
                        return
                    for fallback_event in fallback_events:
                        yield fallback_event
                    return
                previous_meta = initial_snapshot
                current_principal: Principal | None = None
                revalidate = True
                yield _sse("state", _public_meta(previous_meta))
                while True:
                    revalidate = wakes.take_hint() or revalidate
                    if initial_snapshot is not None:
                        meta = initial_snapshot
                        initial_snapshot = None
                    else:
                        # Cleared just before the read, so a notice after the open read
                        # or during this one survives to the next wait.
                        wakes.data.clear()
                        refreshed = await asyncio.to_thread(read_meta, trial_dir)
                        if refreshed is None:
                            current_principal = await reauthorize()
                            if current_principal is None:
                                return
                            fallback_events = await _shipped_closing_events(
                                stream_sessionmaker,
                                current_principal,
                                trial_id,
                                live_relays,
                                output_lease,
                            )
                            if fallback_events is None:
                                yield _sse(
                                    "failed",
                                    {
                                        "state": "failed",
                                        "detail": "live preview unavailable",
                                    },
                                )
                                return
                            for fallback_event in fallback_events:
                                yield fallback_event
                            return
                        meta = refreshed
                    steps = (
                        await asyncio.to_thread(read_steps, trial_dir, after=cursor)
                        if meta.last_step_id > cursor
                        else []
                    )
                    closing = meta.state in _CLOSING_STATES
                    unsupported = meta.state is LiveStreamState.UNSUPPORTED
                    if (
                        revalidate
                        or steps
                        or closing
                        or unsupported
                        or meta != previous_meta
                    ):
                        current_principal = await reauthorize(
                            wakes if revalidate else None
                        )
                        if current_principal is None:
                            return
                        revalidate = False
                    for step in steps:
                        cursor = step["step_id"]
                        yield _sse("step", step, event_id=cursor)
                    if meta != previous_meta:
                        yield _sse("state", _public_meta(meta))
                        previous_meta = meta
                    if unsupported:
                        yield _sse(meta.state.value, _public_meta(meta))
                        return
                    if meta.state is LiveStreamState.DEGRADED:
                        if not degraded_announced:
                            yield _sse(meta.state.value, _public_meta(meta))
                            degraded_announced = True
                    else:
                        degraded_announced = False
                    if closing:
                        (
                            trajectory,
                            availability,
                        ) = await _authoritative_or_projected_trajectory(
                            resolved, trial_dir, stream_sessionmaker, services.secrets
                        )
                        assert current_principal is not None
                        failure = await _closing_failure(
                            meta, resolved, stream_sessionmaker, current_principal
                        )
                        for closing_event in _closing_events(
                            meta, trajectory, availability, failure
                        ):
                            yield closing_event
                        return
                    if await request.is_disconnected() or wakes.shutting_down():
                        return
                    if not wakes.listening():
                        # The listener dropped: this pass authorized once, now close.
                        return
                    async for frame in wakes.keepalive(next_change):
                        yield frame
                    if await request.is_disconnected() or wakes.shutting_down():
                        return
                    if next_change.done():
                        try:
                            next_change.result()
                        except StopAsyncIteration:
                            return
                        next_change = asyncio.create_task(anext(watcher))
        finally:
            await _close_watch(watcher, next_change, stop_watch)

    async def events():
        """The relay's events, or the live directory's, then the close."""
        shutdown = getattr(request.app.state, "stream_shutdown", None)
        if shutdown is not None and shutdown.is_set():
            return
        if resolved.relay is not None:
            async for event in relay_events(resolved.relay):
                yield event
            return
        assert resolved.trial_dir is not None
        async for event in unleased_events(resolved.trial_dir):
            yield event

    return EventStreamResponse(
        events(),
        background=BackgroundTask(resolved.aclose),
        headers={
            "Cache-Control": "private, no-store",
            "Vary": "X-Dev-User",
            "X-Accel-Buffering": "no",
        },
    )


def _trial_folder_watch(
    trial_dir: Path, run_folder: Path | None, stop: asyncio.Event
) -> AsyncGenerator[set[FileChange], None]:
    """2304: the trial's live files, and the run folder's removal after the ship,
    which a watch of the trial folder never reports on macOS."""
    # Review finding shown invalid (.ge-live may not exist yet): `resolve_trial_stream`
    # opens a local stream only after reading `.ge-live/meta.json`, and only the run
    # folder's removal deletes it; `_close_watch` absorbs one that beats the watch.
    live_dir = live_directory(trial_dir)
    live = os.path.realpath(live_dir)
    shipped = None if run_folder is None else os.path.realpath(run_folder)

    # Review finding shown invalid (also keep the trial folder's removal when run_folder
    # is None): nothing removes such a folder; the worker's and `--remove-shipped`'s
    # removals both take only `local_run_folder(job)` and skip a shape it rejects.
    def kept(_change: Change, path: str) -> bool:
        """A file in the trial's live folder, or the run folder itself."""
        real = os.path.realpath(path)
        return os.path.dirname(real) == live or real == shipped

    folders = (live_dir,) if run_folder is None else (live_dir, run_folder.parent)
    return awatch(
        *folders,
        watch_filter=kept,
        recursive=False,
        debounce=50,
        step=10,
        stop_event=stop,
    )


# Review (PR 1834): kept as one helper over three arguments, not a wrapper type. The
# stop event, the watch built on it and the task reading the watch are made together
# and closed together here, so a type would only repackage them.
async def _close_watch(
    watcher: AsyncGenerator[set[FileChange], None],
    next_change: asyncio.Task[set[FileChange]],
    stop: asyncio.Event,
) -> None:
    """1794: end a folder watch by its stop event, never a cancel, which its task group
    swallows; a cancel of this task is kept from it and raised once it has closed."""
    stop.set()
    held: asyncio.CancelledError | None = None
    # Review (PR 1834): no bound is needed. RustNotify.watch reads the stop event on
    # every 10 ms step whatever the folder does, so the watch ends within one step.
    while not next_change.done():
        try:
            # asyncio.wait, unlike awaiting the task, does not pass a cancel on to it.
            await asyncio.wait({next_change})
        except asyncio.CancelledError as cancelled:
            held = cancelled
    try:
        # 2304: a run folder shipped before the watch started fails it with
        # FileNotFoundError, and the stream has then closed from the database.
        with suppress(asyncio.CancelledError, StopAsyncIteration, FileNotFoundError):
            next_change.result()
    finally:
        # Review (PR 1834): the generator is not running once its task is done, and
        # closing it at a yield runs no await, so a cancel cannot land inside aclose.
        await watcher.aclose()
        if held is not None:
            raise held


def _public_meta(meta) -> dict[str, Any]:
    return meta.model_dump(mode="json", exclude={"authoritative_trajectory"})


def _sse(event: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}event: {event}\ndata: {payload}\n\n"


async def _mark_running_analyses(session: DbSession, reads: list[TrialRead]) -> None:
    """Say on each analyzable row whether its newest attempt is pending or running."""
    if not reads:
        return
    # The attempt `GET /trials/{id}/analysis` reads, so the list answers as it would.
    newest = (
        sa.select(TrialAnalysis.source_trial_id, TrialAnalysis.job_id)
        .where(TrialAnalysis.source_trial_id.in_([read.trial_id for read in reads]))
        .distinct(TrialAnalysis.source_trial_id)
        .order_by(
            TrialAnalysis.source_trial_id,
            TrialAnalysis.created_at.desc(),
            TrialAnalysis.job_id.desc(),
        )
        .subquery()
    )
    running = set(
        await session.scalars(
            sa.select(newest.c.source_trial_id)
            .join(JobSubmission, JobSubmission.job_id == newest.c.job_id)
            .where(JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)))
        )
    )
    for read in reads:
        read.analysis_running = read.trial_id in running


def _page_jobs(viewer: QueryViewer) -> sa.Select[Any]:
    """The bound jobs of a page: whether the output is kept, a status only where
    `GET /jobs/{id}` would serve the viewer, and an import's record."""
    readable = job_readable_to(viewer, bound_rows("job_ids"), board=True)
    return sa.select(
        JobSubmission.job_id,
        sa.and_(
            JobSubmission.output_dir.is_not(None),
            JobSubmission.purged_at.is_(None),
        ),
        sa.case((readable, JobSubmission.status)),
        JobSubmission.imported_history,
    ).where(JobSubmission.job_id == sa.any_(bound_ids("job_ids")))


@router.get("", response_model=Page[TrialRead], summary="Search trials")
async def list_trials(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    task_id: Annotated[UUID | None, Query()] = None,
    all_versions: Annotated[
        bool,
        Query(description="With task_id: trials of every version of that task"),
    ] = False,
    task_name: Annotated[str | None, Query(description="Harbor's org/name")] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    agent_name: Annotated[str | None, Query()] = None,
    model_name: Annotated[str | None, Query()] = None,
    dataset_source: Annotated[str | None, Query(description="Dataset/suite")] = None,
    failed_only: Annotated[bool, Query(description="Only trials that errored")] = False,
    dimension: Annotated[
        str | None, Query(description="Reward dimension for min/max filters")
    ] = None,
    min_reward: Annotated[float | None, Query()] = None,
    max_reward: Annotated[float | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[TrialRead]:
    """List trials, filtered.

    You see trials you submitted, plus every trial of a `benchmark`-visible
    task -- the broader rule this route's own comment anticipated for the task
    explorer (SPEC 8.5). A benchmark whose runs nobody may read cannot be
    ranked or compared, and ranking benchmarks by how often they have been run
    is the whole point of the explorer's index.

    Trials you did not submit come back **redacted**: `trial_uri` and
    `submitted_by` are null and `redacted` is true. Widening who may read a
    benchmark's results is not a decision to publish the filesystem those
    results were produced on -- see `services.trial_projection`.

    The predicate is first and applies to the count as well as the page, for
    the reason `services.visibility` gives: a total that disagrees with the
    rows tells the caller how much they are not being shown.
    """
    limit = min(limit, settings.max_page_size)
    conditions: list[sa.ColumnElement[bool]] = [trial_visible_to(principal)]

    # Like GET /runs, all_versions only widens a task_id; alone it filters nothing.
    # Review finding declined (PR 3053 r6): a task id the viewer cannot read names no
    # family here, exactly as in GET /runs, so the two lists agree.
    if task_id is not None and all_versions:
        conditions.append(family_task_ids(principal, task_id, Trial.task_id))
    elif task_id is not None:
        conditions.append(Trial.task_id == task_id)
    if task_name:
        conditions.append(Trial.task_name == task_name)
    if job_id is not None:
        conditions.append(Trial.job_id == job_id)
    if agent_name:
        conditions.append(Trial.agent_name == agent_name)
    if model_name:
        conditions.append(Trial.model_name == model_name)
    if dataset_source:
        conditions.append(Trial.dataset_source == dataset_source)
    if failed_only:
        # A classified attempt failure (166) records no exception_type, so it
        # must be matched on the structured attempt outcome as well.
        conditions.append(
            sa.or_(
                Trial.exception_type.is_not(None),
                Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext == "failed",
            )
        )

    if min_reward is not None or max_reward is not None:
        # EXISTS rather than a join: a trial with several reward dimensions
        # would otherwise be returned once per matching row, and the `total`
        # count would be wrong in the same way.
        reward_conditions = [TrialReward.trial_id == Trial.trial_id]
        if dimension:
            reward_conditions.append(TrialReward.dimension == dimension)
        if min_reward is not None:
            reward_conditions.append(TrialReward.value >= min_reward)
        if max_reward is not None:
            reward_conditions.append(TrialReward.value <= max_reward)
        conditions.append(sa.exists(sa.select(1).where(sa.and_(*reward_conditions))))

    where = sa.and_(*conditions) if conditions else sa.true()
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Trial).where(where)
    )
    rows = list(
        await session.scalars(
            sa.select(Trial)
            .where(where)
            .order_by(Trial.started_at.desc().nullslast(), Trial.trial_id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    # The scores live in `trial_rewards`, so a `TrialRead` built from a `Trial`
    # row carries none and every client listing trials had to fetch each one's
    # rewards separately -- which the task page did not do, leaving its reward
    # column empty and its status heuristic reading finished rows as "running"
    # (ticket 139-A item 2). One `IN` over the page, not a query per row.
    summaries = await trial_reward_summaries(session, [row.trial_id for row in rows])
    solved: dict[UUID, bool | None] = {
        trial_id: flag
        for trial_id, flag in await session.execute(
            sa.select(TrialOutcome.trial_id, TrialOutcome.solved).where(
                TrialOutcome.trial_id.in_([row.trial_id for row in rows])
            )
        )
    }
    # Review finding declined (PR 3053 r6): one primary-key read per page, and every
    # list read names its version; skipping it needs a measured cost first.
    versions = await family_versions(
        session, [row.task_id for row in rows if row.task_id]
    )
    source_job_ids = {row.job_id for row in rows if row.job_id is not None}
    jobs: dict[UUID | None, tuple[bool, RunStatus | None, dict[str, Any] | None]] = {}
    history_job_ids: set[UUID] = set()
    if source_job_ids:
        # The page's jobs in one read; status is selected by `GET /jobs/{id}`'s rule.
        jobs = {
            job_id: (retained, job_status, record)
            for job_id, retained, job_status, record in await viewer_rows(
                session, principal, _page_jobs, job_ids=sorted(source_job_ids)
            )
        }
        # The history read's own function, once for the page; no jobs name no target.
        # Review (STA-1495), shown needed: redacted and unfinished rows mount GE analyze
        # too, and theirs is the refused read this spares, so every row's job is asked.
        target = target_spec(
            round_id=None, group_id=None, job_ids=list(source_job_ids), max_jobs=None
        )
        history_job_ids = set(
            await readable_history_jobs(session, target, principal, refuse=False)
        )
    judge_by_job_id = await judge_selectors_for_jobs(session, source_job_ids)
    preferences = await trial_preferences(
        session, principal, [(row.trial_id, row.job_id) for row in rows]
    )
    scored = await leaderboard_counted_trial_ids(
        session, [row.trial_id for row in rows]
    )
    items: list[TrialRead] = []
    for row in rows:
        read = trial_read(row, principal, scored=row.trial_id in scored)
        retained, read.job_status, record = jobs.get(row.job_id, (False, None, None))
        read.can_analyze = (
            not read.redacted and row.finished_at is not None and retained
        )
        if row.job_id is not None:
            read.analysis_history_readable = row.job_id in history_job_ids
        reward_dimension, reward = summaries.get(row.trial_id, (None, None))
        apply_trial_grade_summary(
            read,
            grade_status=row.grade_status,
            reward_dimension=reward_dimension,
            reward=reward,
            solved=solved.get(row.trial_id),
        )
        read.task_version = run_version(
            record, versions.get(row.task_id) if row.task_id else None
        )
        read.judge = judge_by_job_id.get(row.job_id) if row.job_id else None
        read.human_preference = preferences.get(row.trial_id)
        items.append(read)
    await _mark_running_analyses(session, [read for read in items if read.can_analyze])
    return Page(items=items, total=total or 0, limit=limit, offset=offset)


def _detail_targets(
    viewer: QueryViewer, task: bool, job: bool
) -> sa.CompoundSelect[Any]:
    """The bound task and job a trial's page links to, where the viewer opens them."""
    queries: list[sa.Select[Any]] = []
    if task:
        queries.append(
            sa.select(sa.literal("task"), Task.task_id).where(
                Task.task_id == sa.bindparam("task_id", type_=sa.Uuid),
                visible_to(viewer),
            )
        )
    if job:
        queries.append(
            sa.select(sa.literal("job"), JobSubmission.job_id).where(
                JobSubmission.job_id == sa.any_(bound_ids("job_ids")),
                job_readable_to(viewer, bound_rows("job_ids"), board=True),
            )
        )
    return sa.union_all(*queries)


@router.get("/{trial_id}", response_model=TrialDetail, summary="Trial detail")
async def get_trial(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    trial_id: UUID,
    grading_actions: bool = True,
) -> TrialDetail:
    """Return shared trial evidence and its readable task and job targets.
    `grading_actions=false` leaves the regrade fields, and their reads, out."""
    # The connection is released before the regrade choices' bundle reads.
    read = await load_trial_detail(
        session,
        principal,
        services,
        trial_id,
        grading_actions=grading_actions,
        before_io=session.close,
    )
    targets: dict[str, UUID] = {}
    if read.task_id is not None or read.job_id is not None:
        # Review (STA-1495), shown invalid: a trial with no job passes `[None]`, but a
        # value the kept statement does not bind is never sent to the database.
        rows = await viewer_rows(
            session,
            principal,
            _detail_targets,
            read.task_id is not None,
            read.job_id is not None,
            task_id=read.task_id,
            job_ids=[read.job_id],
        )
        targets = {kind: ident for kind, ident in rows}
    return read.model_copy(
        update={
            "navigation_task_id": targets.get("task"),
            "readable_job_id": targets.get("job"),
        }
    )


@router.post(
    "/{trial_id}/retry-grading",
    response_model=GradingRetryRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Retry grading against retained agent evidence",
)
async def retry_trial_grading(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    trial_id: UUID,
    image_liveness: ImageLivenessDep,
    image_publisher: ImagePublisher,
    settings: ApiConfig,
    body: GradingRetryRequest | None = None,
) -> GradingRetryRead:
    """Retry a trial's grading; a picked version with an unpublished image holds
    the regrade on that publish instead of refusing it."""
    request = body or GradingRetryRequest()
    # A named lane passes the live check a fresh run's lane does (Codex review).
    if request.environment and (
        reasons := await remote_lane_reasons(request.environment, services, session)
    ):
        raise HTTPException(status_code=409, detail="; ".join(reasons))
    admit_version = version_admission(
        session,
        settings=services.settings,
        storage=services.storage,
        image_publisher=image_publisher,
        image_liveness=image_liveness,
    )
    try:
        job = await retry_grading_job(
            session,
            trial_id,
            meter=services.meter,
            principal=principal,
            storage=services.storage,
            judge_credential_id=request.judge_credential_id,
            env=request.env,
            # A counted regrade takes the latest version, whatever the request names.
            task_id=request.task_id if request.purpose == ADDITIONAL_GRADING else None,
            environment=request.environment,
            admit_version=admit_version,
            gateway_route_lifecycle=services.gateway_route_lifecycle,
            estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
            blended_usd_per_million_tokens=(
                settings.job_blended_usd_per_million_tokens
            ),
            may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
            lane_refusal=services.settings.runner.lane_refusal,
            purpose=request.purpose,
        )
    except SpendRefused as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    except JobSubmissionRefused as exc:
        code = 404 if str(exc).startswith("no ") else 409
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=403,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        raise HTTPException(status_code=404, detail=f"no credential {exc}") from exc
    # The stored edge, not the URL: a replacement trial regrades its lineage
    # root (Codex PR 397 r4).
    assert job.retry_of_trial_id is not None
    return GradingRetryRead(
        job_id=job.job_id,
        status=str(job.status),
        retry_of_trial_id=job.retry_of_trial_id,
        grading_purpose=job.grading_purpose,
    )


def _credential_option(credential: UserCredential) -> UserCredentialRead:
    """A candidate credential, described the same way `/settings/credentials`
    does -- one converter, so the two views cannot disagree on health."""
    health = credential_health(credential)
    reason = None if health in RUNNABLE_HEALTH else unusable_reason(credential, health)
    return UserCredentialRead(
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
        label=credential.label,
        fingerprint=credential.fingerprint,
        hint=credential.hint,
        credential_source=credential_source_for(credential.kind),
        health=health,
        usable=reason is None,
        unusable_reason=reason,
        is_default=credential.is_default,
        created_at=credential.created_at,
        last_used_at=credential.last_used_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
    )


def _refusal_detail(exc: TrialAnalysisRefused) -> dict[str, str] | str:
    """The full reason, always -- truncating it is a web-layer bug (170), not
    something the API should make easy by shipping a short message."""
    return {"code": exc.code, "message": str(exc)} if exc.code else str(exc)


def _analysis_lane(services: Services) -> tuple[str, str | None]:
    """The lane an analysis job is stored on, and why this deployment refuses it;
    analysis runs Harbor on the worker's own host, so it uses the default lane."""
    lane = services.settings.runner.environment.value
    return lane, services.settings.runner.lane_refusal(lane)


@router.get(
    "/{trial_id}/analysis-readiness",
    response_model=TrialAnalysisReadiness,
    summary="Whether the caller can launch analysis, and with which credentials",
)
async def get_trial_analysis_readiness(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    trial_id: UUID,
) -> TrialAnalysisReadiness:
    """Server-owned readiness (ticket 170). Guidance for the setup control,
    never authorization -- `POST .../analyze` re-checks everything at launch."""
    trial = await _get_visible_trial(session, principal, trial_id)
    if not (principal.is_admin or trial.submitted_by == principal.user_id):
        raise HTTPException(
            status_code=403, detail="only the trial owner can analyze it"
        )
    readiness = await trial_analysis_readiness(
        session,
        trial,
        user_id=principal.user_id,
        gateway_available=services.gateway_route_lifecycle is not None,
        may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
    )
    options = [_credential_option(c) for c in readiness.credential_options]
    _, lane_refusal = _analysis_lane(services)
    return TrialAnalysisReadiness(
        artifact_available=readiness.artifact_available,
        agent=readiness.agent,
        model=readiness.model,
        credential_required=readiness.credential_required,
        # No credential or artifact repairs a lane this deployment does not run.
        runnable=readiness.runnable and lane_refusal is None,
        blocked_code=None if lane_refusal else readiness.blocked_code,
        blocked_reason=lane_refusal or readiness.blocked_reason,
        credential_options=options,
        preselected_credential_id=readiness.preselected_credential_id,
        platform_gateway_available=services.gateway_route_lifecycle is not None,
    )


@router.post(
    "/{trial_id}/analyze",
    response_model=TrialAnalysisRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Analyze a completed retained trial trajectory",
)
async def analyze_trial(
    settings: ApiConfig,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    registry: HarnessRegistry,
    catalogs: ModelCatalogs,
    trial_id: UUID,
    body: TrialAnalyzeRequest,
) -> TrialAnalysisRead:
    """Queue an analysis of the trial with the chosen agent and model."""
    trial = await _get_visible_trial(session, principal, trial_id)
    if not (principal.is_admin or trial.submitted_by == principal.user_id):
        raise HTTPException(
            status_code=403, detail="only the trial owner can analyze it"
        )
    lane, lane_refusal = _analysis_lane(services)
    if lane_refusal:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=lane_refusal)
    try:
        analysis = await enqueue_trial_analysis(
            session,
            trial,
            agent=body.agent,
            model=body.model,
            credential_id=body.credential_id,
            submitted_by=principal.user_id,
            environment=lane,
            meter=services.meter,
            gateway_lifecycle=services.gateway_route_lifecycle,
            registry=registry,
            catalogs=catalogs,
            may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
            estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
            blended_usd_per_million_tokens=settings.job_blended_usd_per_million_tokens,
        )
    except SpendRefused as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    except TrialAnalysisRefused as exc:
        raise HTTPException(status_code=409, detail=_refusal_detail(exc)) from exc
    return await _analysis_read(session, analysis)


@router.get(
    "/{trial_id}/analysis",
    response_model=TrialAnalysisRead,
    responses={204: {"description": "No analysis attempt exists for this trial"}},
    summary="Latest analysis of a retained trial trajectory",
)
async def get_trial_analysis(
    principal: CurrentUser,
    session: DbSession,
    trial_id: UUID,
    empty_if_absent: bool = False,
) -> TrialAnalysisRead | Response:
    """Return the newest retained trial analysis, or 204 when opted in and absent."""
    trial = await _get_visible_trial(session, principal, trial_id)
    analysis = await session.scalar(
        sa.select(TrialAnalysis)
        .where(TrialAnalysis.source_trial_id == trial.trial_id)
        .order_by(TrialAnalysis.created_at.desc(), TrialAnalysis.job_id.desc())
        .limit(1)
    )
    if analysis is None:
        if empty_if_absent:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        raise HTTPException(status_code=404, detail=f"no analysis for trial {trial_id}")
    return await _analysis_read(session, analysis)


@router.get("/{trial_id}/analyses", response_model=Page[TrialAnalysisRead])
async def list_trial_analyses(
    principal: CurrentUser,
    session: DbSession,
    trial_id: UUID,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Page[TrialAnalysisRead]:
    """List attempt summaries in stable newest-first order without report bodies."""
    await _get_visible_trial(session, principal, trial_id)
    condition = TrialAnalysis.source_trial_id == trial_id
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(TrialAnalysis).where(condition)
    )
    rows = await session.execute(
        sa.select(
            TrialAnalysis.job_id,
            TrialAnalysis.source_trial_id,
            JobSubmission.status,
            TrialAnalysis.agent,
            TrialAnalysis.model,
            TrialAnalysis.created_at,
            TrialAnalysis.result_recorded_at,
            sa.and_(
                TrialAnalysis.report.is_not(None),
                TrialAnalysis.report != sa.JSON.NULL,
            ).label("report_available"),
            sa.func.coalesce(
                sa.func.nullif(TrialAnalysis.error, ""), JobSubmission.last_error
            ).label("error"),
        )
        .join(JobSubmission, JobSubmission.job_id == TrialAnalysis.job_id)
        .where(condition)
        .order_by(TrialAnalysis.created_at.desc(), TrialAnalysis.job_id.desc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[TrialAnalysisRead.model_validate(row) for row in rows.mappings()],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


async def _visible_analysis(
    principal: CurrentUser, session: DbSession, trial_id: UUID, analysis_id: UUID
) -> TrialAnalysis:
    """Bind report visibility to its original source trial."""
    await _get_visible_trial(session, principal, trial_id)
    analysis = await session.get(TrialAnalysis, analysis_id)
    if analysis is None or analysis.source_trial_id != trial_id:
        raise HTTPException(status_code=404, detail="Analysis not found")
    return analysis


@router.get("/{trial_id}/analyses/{analysis_id}", response_model=TrialAnalysisRead)
async def get_trial_analysis_attempt(
    principal: CurrentUser, session: DbSession, trial_id: UUID, analysis_id: UUID
) -> TrialAnalysisRead:
    """Read a specific historical attempt without selecting the latest run."""
    return await _analysis_read(
        session, await _visible_analysis(principal, session, trial_id, analysis_id)
    )


@router.get(
    "/{trial_id}/analyses/{analysis_id}/report",
    response_class=Response,
    responses={
        200: {"content": {"text/markdown": {"schema": {"type": "string"}}}},
        402: PAYMENT_REQUIRED,
    },
)
async def get_trial_analysis_report(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    trial_id: UUID,
    analysis_id: UUID,
) -> Response:
    """Serve saved Markdown, retaining historical JSON reports on first read."""
    analysis = await _visible_analysis(principal, session, trial_id, analysis_id)
    if analysis.report is None:
        raise HTTPException(status_code=404, detail="Analysis report is not available")
    transfer = await paid_download(
        session, principal.user_id, LocalTransfer.TRIAL_DOWNLOAD, trial_id
    )
    digest = await retain_analysis_markdown(session, analysis, services.storage)
    size = await services.storage.stat(digest)

    def read() -> Iterator[bytes]:
        """Stream verified report bytes without buffering the whole document."""
        with services.storage.open_reader(digest, expected_size=size) as stream:
            while chunk := stream.read(64 * 1024):
                yield chunk

    timestamp = analysis.created_at.strftime("%Y%m%dT%H%M%SZ")
    filename = f"analysis-{timestamp}-{analysis_id}.md"
    await session.commit()
    await session.close()
    return MeteredStreamingResponse(
        iterate_in_threadpool(read()),
        transfer=transfer,
        media_type="text/markdown",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get(
    "/{trial_id}/rewards",
    response_model=list[TrialRewardRead] | TrialRewardsRead,
    summary="Per-dimension rewards for a trial",
)
async def get_trial_rewards(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    trial_id: UUID,
    include_declared_grading_type: Annotated[
        bool,
        Query(
            description="Wrap the rows with the declared grading method of a task "
            "the viewer may read; without it the response is the plain array."
        ),
    ] = False,
) -> list[TrialRewardRead] | TrialRewardsRead:
    """`VerifierResult.rewards`, one row per dimension.

    `dimension` is rewardkit's reward name -- the subdirectory under `tests/`,
    or `"reward"` for a single-dimension task. It is not a criterion id;
    per-criterion detail is in `reward-details.json` and joins to GT grades
    through the criterion id (SPEC 3.3).
    """
    trial = await _get_visible_trial(session, principal, trial_id)
    rewards = await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id == trial_id)
        .order_by(TrialReward.dimension)
    )
    rows = [TrialRewardRead.model_validate(row) for row in rewards]
    if not include_declared_grading_type:
        return rows
    declared = (
        None
        if trial.task_id is None
        else await read_declared_grading_type(
            session, storage, principal, trial.task_id
        )
    )
    return TrialRewardsRead(rewards=rows, declared_grading_type=declared)


@router.get(
    "/{trial_id}/gradings",
    response_model=list[TrialGradingRead],
    summary="Every grading of the run this trial stands for, the counted one first",
)
async def get_trial_gradings(
    principal: CurrentUser, session: DbSession, trial_id: UUID
) -> list[TrialGradingRead]:
    """The original grade, replacing regrades and other judges' gradings of one run,
    each with its judge, reward and criteria; only the counted one scores the run."""
    trial = await _get_visible_trial(session, principal, trial_id)
    try:
        gradings = await trial_gradings(session, principal, trial)
    except JobSubmissionRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return [
        TrialGradingRead(
            trial_id=grading.trial_id,
            job_id=grading.job_id,
            purpose=grading.purpose,
            counted=grading.counted,
            job_status=grading.job_status,
            submitted_at=grading.submitted_at,
            judge=grading.judge,
            reward_dimension=grading.reward_dimension,
            reward=grading.reward,
            rewards=[TrialRewardRead.model_validate(row) for row in grading.rewards],
            criterion_results=[
                TrialCriterionResultRead.model_validate(row) for row in grading.criteria
            ],
        )
        for grading in gradings
    ]


@router.get(
    "/{trial_id}/human-review",
    response_model=TrialHumanReviewRead,
    summary="Saved human review decisions on this trial's output",
)
async def get_trial_human_review(
    principal: CurrentUser, session: DbSession, trial_id: UUID
) -> TrialHumanReviewRead:
    """Every reviewer's current decision on each round that showed this trial's output,
    readable by anyone who can open the trial."""
    # Review note: peers' decisions are readable here before a reviewer votes. The
    # product owner chose that weaker blindness for these reads (2026-11-02), so no
    # vote-closing gate or reveal hides reviewer rows from a reader of the trial.
    trial = await _get_visible_trial(session, principal, trial_id)
    return await trial_review(session, principal, trial.trial_id, trial.job_id)


MAX_GRADING_REPORTS = 32
MAX_GRADING_READ_BYTES = 32 * 1024 * 1024


@router.get("/{trial_id}/grading-details", response_model=RetainedGradingRead)
async def get_trial_grading_details(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    storage: Storage,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
) -> RetainedGradingRead:
    """Read retained reports under artifact visibility without certifying scores."""
    trial = await _get_visible_trial(session, principal, trial_id)
    task_id = trial.task_id
    # Artifact visibility permits inspection independently of score admission.
    # Refusing invalid evidence here would hide the retained report being diagnosed.
    invalid = (trial.harbor_payload or {}).get("_ge_evidence_authority") in {
        "invalid",
        "absent",
    }
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
    )
    if resolved is None:
        raise HTTPException(status_code=404, detail="No retained trial artifacts")
    try:
        catalog = await _run_reader(resolved, list_grading_reports)
        reports: dict[str, int] = {}
        directories: set[str] = set()
        budget_errors: list[str] = []
        remaining = MAX_GRADING_READ_BYTES
        for name, size in sorted(
            catalog.items(),
            key=lambda item: (
                not item[0].startswith("verifier/"),
                item[0].rsplit("/", 1)[0],
            ),
        ):
            directory = name.rsplit("/", 1)[0]
            if directory in directories:
                continue
            directories.add(directory)
            if len(reports) >= MAX_GRADING_REPORTS or size > remaining:
                budget_errors.append("Grading read budget omitted report: " + name)
                continue
            reports[name] = size
            remaining -= size
        names = list(reports)
        companions: dict[str, Any] = {}
        companion_errors: dict[str, str] = {}
        paths: set[str] = set()
        for name in names:
            row = next(
                row
                for row in VERIFIER_DETAIL_FORMATS
                if name.endswith("/" + row.filename)
            )
            if row.companion is None or task_id is None:
                continue
            parts = name.split("/")
            paths.add(
                companion_path(row.companion, parts[1] if parts[0] == "steps" else None)
            )
        try:
            entries = (
                await read_visible_task_manifest(
                    session, storage, principal, task_id, before_io=session.close
                )
                if paths and task_id is not None
                else ()
            )
        except TaskTreeError:
            # The refusal comes after the digest query, so the report reads release it.
            await session.close()
            entries = ()
        semaphore = asyncio.Semaphore(4)

        async def read_companion(path: str) -> None:
            """Read a budgeted companion under the request's concurrency bound."""
            async with semaphore:
                try:
                    file = await read_manifest_file(storage, entries, path)
                    companion = json.loads(file.content)
                    if not isinstance(companion, dict):
                        raise ValueError("rubric must be an object")
                    companions[path] = companion
                except (TaskTreeError, ValueError, RecursionError):
                    companion_errors[path] = (
                        "The task rubric could not be loaded; "
                        "report text is shown where available."
                    )

        selected_paths: list[str] = []
        for path in sorted(paths):
            entry = next((entry for entry in entries if entry.path == path), None)
            size = (entry.size or 0) + 1 if entry is not None else 0
            if size > remaining:
                companion_errors[path] = (
                    "Grading read budget omitted task rubric: " + path
                )
                continue
            remaining -= size
            selected_paths.append(path)
        await asyncio.gather(*(read_companion(path) for path in selected_paths))
        result = await _run_reader(
            resolved,
            normalize_retained_grading,
            names,
            companions,
            companion_errors,
            reports,
        )
        result.errors.extend(budget_errors)
        if result.errors:
            result.status = "incomplete"
        result.evidence_invalid = invalid
        return result
    finally:
        await resolved.aclose()


@router.get(
    "/{trial_id}/artifacts",
    response_model=list[TrialArtifactRead],
    summary="Traces and retained outputs this trial produced",
)
async def list_trial_artifacts(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    storage: Storage,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    response: Response,
    cursor: str = "",
    outputs: bool = True,
    task_log: TaskLogAsked = False,
) -> list[TrialArtifactRead]:
    """Visible trace groups; follow X-Next-Cursor as `cursor`, even past an empty page.
    Trial-wide files are on the first page; `outputs=false` skips the output files."""
    record_artifact_list_request(
        outputs=outputs,
        task_log=bool(task_log),
        paged=bool(cursor),
    )
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
        task_storage=storage if task_log else None,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    with measure_stage("reader_ms"):
        rows, following = await _read_resolved_artifact(
            resolved, artifact_page, cursor, outputs
        )
    if following:
        response.headers["X-Next-Cursor"] = following
    return rows


@router.get(
    "/{trial_id}/artifacts/projected-transcript",
    response_model=ProjectedTranscriptRead,
    summary="Re-fold a single-agent-step transcript at any size (181)",
)
async def get_trial_projected_transcript(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
) -> ProjectedTranscriptRead:
    """A retained trial's raw transcript re-folded when the sealed trajectory is
    one agent step (181): its stored row (SN-U7b), else projected once and stored."""
    known, projected = await _stored_trial_projection(session, principal, trial_id)
    # Stored rows are masked on read too: a row an earlier first view kept had only
    # the shape-based scrub.
    job_id = await session.scalar(
        sa.select(Trial.job_id).where(Trial.trial_id == trial_id)
    )
    scrubber = await run_scrubber(
        session, services.secrets, job_id, before_io=session.close
    )
    if scrubber is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="transcript withheld: the run's credentials cannot be masked",
        )
    if known:
        projected = await transcript_projection.masked_off_loop(projected, scrubber)
    else:
        resolved = await _resolve_trial_artifacts(
            session,
            principal,
            artifact_storage,
            original_artifact_storage,
            trial_id,
            lane_outputs=lane_outputs,
            secrets=None,
        )
        if resolved is None:
            # No second access check: _stored_trial_projection 404s invisible or
            # purged trials before any row is read; deletion removes these rows.
            stale = await transcript_projection.stale_projection(session, trial_id)
            if stale is not None:
                return await transcript_projection.masked_off_loop(stale, scrubber)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
            )
        try:
            # A wait cancelled before a slot frees still releases the bucket client;
            # the mask runs in the same call, so the slot is held until it is done.
            async with transcript_projection.PROJECTION_SLOTS:
                projected = await _run_reader(
                    resolved,
                    lambda artifacts: transcript_projection.masked_projection(
                        project_single_step_transcript(
                            artifacts.trial_dir, artifacts.agent_name, artifacts.tree
                        ),
                        scrubber,
                    ),
                )
        finally:
            await resolved.aclose()
        # The request's session commits this when the response is sent.
        if projected is not None:
            await transcript_projection.record_projection(session, trial_id, projected)
    if projected is None:
        stale = await transcript_projection.stale_projection(session, trial_id)
        if stale is not None:
            return await transcript_projection.masked_off_loop(stale, scrubber)
        await transcript_projection.record_projection(session, trial_id, None)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no projectable transcript for trial {trial_id}",
        )
    return projected


@router.get(
    "/{trial_id}/outputs/download",
    summary="One retained output, scrubbed, as a file",
    response_class=StreamingResponse,
    responses={402: PAYMENT_REQUIRED},
)
async def download_trial_output(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    archive: Annotated[str, Query(min_length=1)],
    member: Annotated[str, Query(min_length=1)],
) -> StreamingResponse:
    """One retained output file of the trial, as an attachment."""
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    transfer = await _trial_download_transfer(session, principal, trial_id, resolved)
    download = await _open_resolved_download(
        resolved, open_output_member_download, archive, member
    )
    if download is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no output {member!r} for trial {trial_id}",
        )
    return _AttachmentResponse(download, resolved, transfer)


@router.get(
    "/{trial_id}/outputs/content",
    response_model=TrialOutputMemberContent,
    summary="One retained text output, bounded and scrubbed",
)
async def get_trial_output(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    archive: Annotated[str, Query(min_length=1)],
    member: Annotated[str, Query(min_length=1)],
) -> TrialOutputMemberContent:
    """One retained output file's content, for preview."""
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    output = await _read_resolved_artifact(
        resolved, read_output_member, archive, member
    )
    if output is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no readable output {member!r} for trial {trial_id}",
        )
    return output


@router.get(
    "/{trial_id}/artifacts/{name:path}/download",
    summary="One trace, whole and scrubbed, as a file",
    response_class=StreamingResponse,
    responses={402: PAYMENT_REQUIRED},
)
async def download_trial_artifact(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    storage: Storage,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    name: str,
    task_log: TaskLogAsked = False,
) -> StreamingResponse:
    """The whole scrubbed trace, streamed as an attachment (140.C).

    Declared before the JSON route below because `{name:path}` is greedy and
    would otherwise swallow `/download` into the artifact name.
    """
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
        task_storage=storage if task_log else None,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    transfer = await _trial_download_transfer(session, principal, trial_id, resolved)
    download = await _open_resolved_download(
        resolved,
        open_artifact_download,
        name,
        slotted=name == "agent/trajectory.json",
    )
    if download is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no artifact {name!r} for trial {trial_id}",
        )
    return _AttachmentResponse(download, resolved, transfer)


@router.get(
    "/{trial_id}/artifacts/{name:path}",
    response_model=TrialArtifactContent,
    responses={
        204: {
            "description": "A trajectory scope this viewer may read has no readable "
            "preview; sent only when `empty_if_unavailable` is true"
        }
    },
    summary="One trace, scrubbed: whole, or its tail with `truncated` set",
)
async def get_trial_artifact(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    storage: Storage,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    name: str,
    empty_if_unavailable: Annotated[
        bool,
        Query(
            description="For the combined, root or per-step trajectory of a trial "
            "you may read, answer 204 with no body instead of 404 when no preview "
            "is readable"
        ),
    ] = False,
    task_log: TaskLogAsked = False,
) -> TrialArtifactContent | Response:
    """One named trace as scrubbed text, or its tail when it is larger than one read.

    `name` is matched against the closed catalog the listing route returns, so
    a name we did not compute never reaches the filesystem. A larger trace
    serves its tail with `truncated` set; readers fetch it whole from `/download`,
    which streams, so no request holds a whole file in memory.
    """
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        lane_outputs=lane_outputs,
        secrets=services.secrets,
        task_storage=storage if task_log else None,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    slotted = name == "agent/trajectory.json"
    if slotted:
        try:
            await session.close()
        except BaseException:
            await resolved.aclose()
            raise
    artifact = await _read_resolved_artifact(
        resolved, read_artifact, name, slotted=slotted
    )
    if artifact is None:
        from ge_api.services.trial_display import valid_artifact_path

        if empty_if_unavailable and not resolved.purged and valid_artifact_path(name):
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no artifact {name!r} for trial {trial_id}",
        )
    return artifact


async def _stored_trial_projection(
    session: DbSession, principal: Principal, trial_id: UUID
) -> tuple[bool, ProjectedTranscriptRead | None]:
    """(whether a visible trial's projection is already decided, the projection);
    404 for a trial this principal may not read, before any row is read."""
    agent_name = await session.scalar(
        sa.select(Trial.agent_name).where(
            Trial.trial_id == trial_id,
            trial_traces_visible_to(principal),
            ~sa.exists().where(
                JobSubmission.job_id == Trial.job_id,
                JobSubmission.purged_at.is_not(None),
            ),
        )
    )
    if agent_name is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    if not projection_eligible(agent_name):
        return True, None
    return await transcript_projection.stored_projection(session, trial_id)


async def _owned_run_folder_trial(
    principal: Principal, session: DbSession, trial_id: UUID
) -> Trial:
    """The folder holds the run configuration the detail route redacts, so it is
    the submitter's and an admin's only, decided before any tree is fetched."""
    trial = await owned_run_folder_trial(session, principal, trial_id)
    if trial is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
        )
    return trial


async def _run_folder_of(
    principal: Principal,
    session: DbSession,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputStorage | None,
    trial_id: UUID,
    secrets: SecretStore | None,
    phase: str | None = None,
) -> ResolvedTrialArtifacts:
    """The trial's run folder, or with *phase* `agent` its regraded agent-tree folder,
    for its submitter or an admin; 404 otherwise."""
    missing = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"no trial {trial_id}"
    )
    trial = await _owned_run_folder_trial(principal, session, trial_id)
    resolved = await _resolve_trial_artifacts(
        session,
        principal,
        artifact_storage,
        original_artifact_storage,
        trial_id,
        trial=trial,
        lane_outputs=lane_outputs,
        secrets=secrets,
        phase=phase,
    )
    if resolved is None:
        raise missing
    return resolved


_TRAJECTORY_DOWNLOAD_SECONDS = 60.0


class _AttachmentResponse(MeteredStreamingResponse):
    """A download that closes its chunks and the trial's bucket client however the
    body ends; the combined trajectory download also has a send deadline."""

    def __init__(
        self,
        download: ArtifactDownload,
        resolved: ResolvedTrialArtifacts,
        transfer: TransferMeta,
    ) -> None:
        """Retain the closeable iterator, including before the first body chunk."""
        self.download = download
        self.resolved = resolved
        super().__init__(
            iterate_in_threadpool(download.chunks),
            transfer=transfer,
            media_type=download.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{download.filename}"'
            },
        )

    async def stream_response(self, send: Send) -> None:
        """Apply the trajectory send deadline before metering settles the bytes."""
        deadline = _TRAJECTORY_DOWNLOAD_SECONDS if self.download.deadline else None
        try:
            async with asyncio.timeout(deadline):
                await super().stream_response(send)
        except TimeoutError:
            logger.info("Trajectory download exceeded its response deadline")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Release both resources however the response ends."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                close = getattr(self.download.chunks, "close", None)
                try:
                    if close is not None:
                        await run_in_threadpool(close)
                finally:
                    await self.resolved.aclose()


async def _trial_download_transfer(
    session: DbSession,
    principal: Principal,
    trial_id: UUID,
    resolved: ResolvedTrialArtifacts,
) -> TransferMeta:
    """Retain the checked payer and release the DB or unused artifact storage."""
    try:
        transfer = await paid_download(
            session, principal.user_id, LocalTransfer.TRIAL_DOWNLOAD, trial_id
        )
        await session.close()
    except BaseException:
        with anyio.CancelScope(shield=True):
            await resolved.aclose()
        raise
    return transfer


@router.get(
    "/{trial_id}/files",
    response_model=TrialFileListing,
    summary="Every retained file of the trial's run folder (451)",
)
async def list_trial_files(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    directory: str | None = None,
    phase: RunFolderPhase = None,
) -> TrialFileListing:
    """Harbor's job folder for this trial, for its submitter or an admin; with
    *directory*, one directory's files and children (452), from the manifest."""
    resolved = await _run_folder_of(
        principal,
        session,
        artifact_storage,
        original_artifact_storage,
        lane_outputs,
        trial_id,
        secrets=services.secrets,
        phase=phase,
    )
    return await _read_resolved_artifact(resolved, list_run_files, directory)


@router.get(
    "/{trial_id}/files/content",
    response_model=TrialFileContent,
    summary="One text file of the run folder, bounded and scrubbed (451)",
)
async def get_trial_file(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    path: str,
    phase: RunFolderPhase = None,
) -> TrialFileContent:
    """One run-folder file's content, for preview."""
    resolved = await _run_folder_of(
        principal,
        session,
        artifact_storage,
        original_artifact_storage,
        lane_outputs,
        trial_id,
        secrets=services.secrets,
        phase=phase,
    )
    content = await _read_resolved_artifact(resolved, read_run_file, path)
    if content is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no previewable file {path!r} for trial {trial_id}",
        )
    return content


@router.get(
    "/{trial_id}/files/download",
    summary="One file of the run folder, whole and scrubbed (451)",
    response_class=StreamingResponse,
    responses={402: PAYMENT_REQUIRED},
)
async def download_trial_file(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    path: str,
    phase: RunFolderPhase = None,
) -> StreamingResponse:
    """One run-folder file, as an attachment."""
    resolved = await _run_folder_of(
        principal,
        session,
        artifact_storage,
        original_artifact_storage,
        lane_outputs,
        trial_id,
        secrets=services.secrets,
        phase=phase,
    )
    transfer = await _trial_download_transfer(session, principal, trial_id, resolved)
    download = await _open_resolved_download(resolved, open_run_file_download, path)
    if download is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no file {path!r} for trial {trial_id}",
        )
    return _AttachmentResponse(download, resolved, transfer)


@router.get(
    "/{trial_id}/files/build-logs",
    response_model=list[TrialBuildLogRead],
    summary="The image build logs a trial left, in its folder or the agent tree's",
)
async def list_trial_build_logs(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
) -> list[TrialBuildLogRead]:
    """#2281: each build log of the trial's run folder and its regraded agent-tree
    folder, with the `phase` that serves it, for its submitter or an admin."""
    trial = await _owned_run_folder_trial(principal, session, trial_id)
    logs: list[TrialBuildLogRead] = []
    # Review (2026-11-18), shown invalid: either tree failing to read is a 503 for the
    # list, because a partial list would look complete and could hide the grader tree's
    # `image-build-tests.jsonl`; the error box shows the failure instead.
    for phase in (None, AGENT_PHASE):
        resolved = await _resolve_trial_artifacts(
            session,
            principal,
            artifact_storage,
            original_artifact_storage,
            trial_id,
            trial=trial,
            lane_outputs=lane_outputs,
            secrets=services.secrets,
            phase=phase,
        )
        # Review (2026-11-19), shown invalid: a tree whose stored copy is gone is a
        # miss, as on every run-folder route (PR 445 B7), so it adds no rows. A 503
        # here would promise that a retry could bring back a log that no longer exists.
        if resolved is not None:
            logs += await _read_resolved_artifact(resolved, build_logs, phase)
    return logs


@router.get(
    "/{trial_id}/files/archive",
    summary="The whole run folder as one scrubbed tar.gz (451)",
    response_class=StreamingResponse,
    responses={402: PAYMENT_REQUIRED},
)
async def download_trial_run_folder(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
    phase: RunFolderPhase = None,
) -> StreamingResponse:
    """The whole run folder as one scrubbed tar.gz."""
    resolved = await _run_folder_of(
        principal,
        session,
        artifact_storage,
        original_artifact_storage,
        lane_outputs,
        trial_id,
        secrets=services.secrets,
        phase=phase,
    )
    transfer = await _trial_download_transfer(session, principal, trial_id, resolved)
    try:
        download = await _open_resolved_download(resolved, open_run_folder_archive)
    except RunFolderTooLarge as refusal:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(refusal)
        ) from refusal
    assert download is not None
    return _AttachmentResponse(download, resolved, transfer)


async def _run_reader(resolved: ResolvedTrialArtifacts, reader: Any, *args: Any) -> Any:
    """Run a blocking reader in a thread; a cancelled request waits for it."""
    worker = asyncio.create_task(asyncio.to_thread(reader, resolved, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        with suppress(BaseException):
            worker.result()
        raise cancelled


async def _read_resolved_artifact(
    resolved: ResolvedTrialArtifacts,
    reader: Any,
    *args: Any,
    slotted: bool = False,
) -> Any:
    """One bounded read of the trial; its bucket client is released after."""
    try:
        if slotted:
            return await transcript_projection.run_in_projection_slot(
                partial(reader, resolved, *args)
            )
        return await _run_reader(resolved, reader, *args)
    finally:
        await resolved.aclose()


async def _open_resolved_download(
    resolved: ResolvedTrialArtifacts,
    reader: Any,
    *args: Any,
    slotted: bool = False,
) -> ArtifactDownload | None:
    """Open a streaming download; release the bucket client now on refusal."""
    try:
        if slotted:
            download = await transcript_projection.run_in_projection_slot(
                partial(reader, resolved, *args)
            )
        else:
            download = await _run_reader(resolved, reader, *args)
    except BaseException:
        await resolved.aclose()
        raise
    if download is None:
        await resolved.aclose()
    return download


async def _resolve_trial_artifacts(
    session: DbSession,
    principal: Principal,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    trial_id: UUID,
    *,
    trial: Trial | None = None,
    lane_outputs: LaneOutputStorage | None = None,
    secrets: SecretStore | None,
    phase: str | None = None,
    task_storage: ObjectStorage | None = None,
) -> ResolvedTrialArtifacts | None:
    """The trial's artifacts, masked by the run's credentials when *secrets* is given;
    a lane bucket outage or credentials that cannot be masked is a 503."""
    try:
        return await _resolve_trial_artifacts_or_raise(
            session,
            principal,
            artifact_storage,
            original_artifact_storage,
            trial_id,
            trial=trial,
            lane_outputs=lane_outputs,
            secrets=secrets,
            phase=phase,
            task_storage=task_storage,
        )
    except (LaneOutputUnavailable, RunCredentialsUnmaskable) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


async def _resolve_trial_artifacts_or_raise(
    session: DbSession,
    principal: Principal,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    trial_id: UUID,
    *,
    trial: Trial | None = None,
    lane_outputs: LaneOutputStorage | None = None,
    secrets: SecretStore | None = None,
    phase: str | None = None,
    task_storage: ObjectStorage | None = None,
) -> ResolvedTrialArtifacts | None:
    """The trial's artifacts, raising `LaneOutputUnavailable` on an outage."""
    return await resolve_trial_artifacts(
        session,
        principal,
        trial_id,
        trial=trial,
        storage=artifact_storage,
        original_storage=original_artifact_storage,
        lane_output_storage=lane_outputs,
        secrets=secrets,
        phase=phase,
        task_storage=task_storage,
    )


async def _get_visible_trial(session: DbSession, principal, trial_id: UUID) -> Trial:
    """Fetch a trial this principal may read, or 404."""
    return await visible_trial(session, principal, trial_id)


@router.get("/{trial_id}/display", summary="Prepared completed trajectory metadata")
async def get_trial_display(
    principal: CurrentUser,
    session: DbSession,
    trial_id: UUID,
    artifact_path: str = "agent/trajectory.json",
) -> dict[str, Any]:
    """Read current authorized metadata without opening retained artifact storage."""
    from ge_api.services.trial_display import read_display, valid_artifact_path

    if not valid_artifact_path(artifact_path):
        raise HTTPException(status_code=422, detail="invalid trajectory artifact path")
    result = await read_display(session, principal, trial_id, artifact_path)
    if result is None:
        raise HTTPException(status_code=404, detail=f"no trial {trial_id}")
    return result


@router.get(
    "/{trial_id}/display/chunks", summary="Page prepared trajectory step fragments"
)
async def get_trial_display_chunks(
    principal: CurrentUser,
    session: DbSession,
    trial_id: UUID,
    revision: str,
    artifact_path: str = "agent/trajectory.json",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=16)] = 8,
) -> dict[str, Any]:
    """Authorize every bounded page and never mix fragments from different revisions."""
    from ge_api.services.trial_display import read_chunks, valid_artifact_path

    if not valid_artifact_path(artifact_path):
        raise HTTPException(status_code=422, detail="invalid trajectory artifact path")
    result = await read_chunks(
        session, principal, trial_id, artifact_path, revision, offset, limit
    )
    if result is None:
        raise HTTPException(status_code=404, detail=f"no trial {trial_id}")
    return result


@router.post(
    "/{trial_id}/display/retry", summary="Retry completed trajectory preparation"
)
async def retry_trial_display(
    principal: CurrentUser,
    session: DbSession,
    trial_id: UUID,
    artifact_path: str = "agent/trajectory.json",
) -> dict[str, Any]:
    """Restart a bounded preparation attempt only after an explicit viewer request."""
    from ge_api.services.trial_display import retry_display, valid_artifact_path

    if not valid_artifact_path(artifact_path):
        raise HTTPException(status_code=422, detail="invalid trajectory artifact path")
    result = await retry_display(session, principal, trial_id, artifact_path)
    if result is None:
        raise HTTPException(status_code=404, detail=f"no trial {trial_id}")
    return result
