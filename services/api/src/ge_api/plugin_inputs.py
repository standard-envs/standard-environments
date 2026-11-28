"""Inputs for `ra_fetch.py --recorded`: the read routes' responses as the launcher, less
a trial's retry choices, and each served run file (`plugin_exec.stage_run_files`)."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Awaitable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import AnalysisTarget
from ge_api.comparison_limits import (
    COMPARISON_FILES,
    MAX_COMPARISON_INPUT_BYTES,
    encode_comparison_snapshot,
)
from ge_api.db.tables import (
    Analysis,
    AnalysisEvent,
    AnalysisJob,
    AnalysisSource,
    AnalysisTrial,
    JobSubmission,
    RunGroup,
    User,
)

# Review (PR 827), by design: the recorder calls the read routes themselves, so the
# recorded bodies and their access checks are exactly what `ra_fetch` gets over HTTP;
# a service copy would be a second owner of that schema to keep in step.
from ge_api.routers.jobs import get_job
from ge_api.routers.rounds import read_completed_round
from ge_api.routers.run_groups import get_run_group, list_run_group_lineage
from ge_api.routers.tasks import get_task, list_task_tree
from ge_api.services.analyses import (
    AnalysisTargetSpec,
    analysis_facts,
    find_analysis_file,
    read_analysis_file,
    read_recommendations,
    reads_private_evidence,
    recommendation_followup_error,
    require_comparison_metrics,
    resolve_target,
    target_input_trials,
)
from ge_api.services.cli_evidence_storage import build_private_evidence_storage
from ge_api.services.human_review_results import trial_preferences
from ge_api.services.improvement_issues import issue_context
from ge_api.services.job_logs import lane_output_storage_for, live_relay_store_for
from ge_api.services.run_group_visibility import submitter_evidence_readable_for_retry
from ge_api.services.run_outputs import LaneOutputStorage, LiveRelayStore
from ge_api.services.trial_artifacts import (
    AGENT_PHASE,
    IMAGE_BUILD_LOG,
    ResolvedTrialArtifacts,
    open_run_file_download,
    resolve_trial_artifacts,
    run_file_pages,
    stored_run_file,
)
from ge_api.services.trial_projection import load_trial_detail
from ge_api.services.trial_records import ATIF, locate, record_paths, recorded
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services, build_object_storage
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    RUN_FILES_LIST,
    STAGE_CONCURRENCY,
    Plugin,
    publish_skill,
)

#: The recorded responses' file name inside the inputs folder (`ra_fetch.RecordedApi`).
RESPONSES_FILE = "responses.json"
#: An event run's input: the intake's verdict, inside the inputs folder.
EVENT_FILE = "event.json"
#: Where a run's files sit inside the inputs folder.
_RUN_FILES = "files/"
#: The key in *seen*, outside the uploaded responses, listing the trials a group's
#: values came from when staging read it.
_GROUP_TRIALS = "group-trials"
#: Lineage rows read per call while recording a run group's whole lineage.
_LINEAGE_PAGE = 500
#: Tree entries read per call while recording a task's tree, the route's maximum.
_TREE_PAGE = 500
#: Bound simultaneous comparison staging per worker.
COMPARISON_STAGE_CONCURRENCY = 2


@dataclass(frozen=True)
class RunReads:
    """The stores the run routes read from, built as the API's dependencies are."""

    services: Services
    api_settings: ApiSettings
    artifact_storage: ObjectStorage
    original_storage: ObjectStorage
    lane_outputs: LaneOutputStorage
    live_relays: LiveRelayStore
    comparison_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(COMPARISON_STAGE_CONCURRENCY)
    )


def run_reads(services: Services, api_settings: ApiSettings) -> RunReads:
    """The stores `ge_api.deps` hands the routes, for a caller outside a request."""
    artifact_storage = build_object_storage(services.settings)
    return RunReads(
        services=services,
        api_settings=api_settings,
        artifact_storage=artifact_storage,
        original_storage=build_private_evidence_storage(
            services.settings, api_settings, artifact_storage
        ),
        lane_outputs=lane_output_storage_for(services.settings, services.storage),
        live_relays=live_relay_store_for(services.settings),
    )


class _Recorder:
    """One target's recorded responses, by the path `ra_fetch` requests."""

    def __init__(
        self, session: AsyncSession, reads: RunReads, principal: Principal
    ) -> None:
        """A recorder reading as *principal*."""
        self.session = session
        self.reads = reads
        self.principal = principal
        self.responses: dict[str, Any] = {}
        self.group_trials: list[UUID] = []

    async def read(self, route: str, call: Awaitable[Any]) -> Any | None:
        """The route's body, recorded; None (and nothing recorded) when it is a 404."""
        try:
            body = jsonable_encoder(await call)
        except HTTPException as exc:
            if exc.status_code == 404:
                return None
            raise
        self.responses[route] = body
        return body

    async def job(
        self,
        job_id: str,
        selected_trials: set[str] | None = None,
        *,
        redact: bool = True,
    ) -> dict[str, Any] | None:
        """Record a job and task, limiting trials to selected_trials when given; a
        refinement also *redact*s the job to its status fields, a row scope does not."""
        p, s = self.principal, self.session
        job = await self.read(
            f"/jobs/{job_id}", get_job(p, s, self.reads.live_relays, UUID(job_id))
        )
        if job is None:
            return None
        if selected_trials is not None and not redact:
            job = dict(job)
            self.responses[f"/jobs/{job_id}"] = job
            for key in ("trial_ids", "live_trial_ids"):
                job[key] = [t for t in job.get(key, []) if str(t) in selected_trials]
        elif selected_trials is not None:
            job = {
                key: job[key]
                for key in (
                    "job_id",
                    "task_id",
                    "draft_revision_id",
                    "kind",
                    "status",
                    "last_error",
                    "failure_stage",
                    "failure_reason",
                    "failure_retryable",
                    "submitted_at",
                    "started_at",
                    "finished_at",
                    "trial_ids",
                )
                if key in job
            }
            self.responses[f"/jobs/{job_id}"] = job
            job["trial_ids"] = [
                t for t in job["trial_ids"] if str(t) in selected_trials
            ]
        # One batched read of the trials' human preferences, as the trials list does.
        preferences = await trial_preferences(
            s, p, [(UUID(str(trial_id)), UUID(job_id)) for trial_id in job["trial_ids"]]
        )
        for trial_id in job["trial_ids"]:
            # A run reads evidence: the retry choices read every task version's bundle.
            await self.read(
                f"/trials/{trial_id}",
                load_trial_detail(
                    s,
                    p,
                    self.reads.services,
                    UUID(str(trial_id)),
                    grading_actions=False,
                    preferences=preferences,
                ),
            )
        await self.task(job["task_id"])
        return job

    async def task(self, task_id: str | None) -> None:
        """One task and its file tree, once."""
        route = f"/tasks/{task_id}"
        if task_id is not None and route not in self.responses:
            storage = self.reads.services.storage
            await self.read(
                route, get_task(self.principal, self.session, storage, UUID(task_id))
            )
            await self.tree(UUID(task_id))

    async def tree(self, task_id: UUID) -> None:
        """A task's whole file tree as one page, which the plugin hashes to tell a
        regrade variant from different work; nothing is recorded on a 404 or 409."""
        storage = self.reads.services.storage
        entries: list[Any] = []
        while True:
            try:
                page = jsonable_encoder(
                    await list_task_tree(
                        self.principal,
                        self.session,
                        storage,
                        task_id,
                        _TREE_PAGE,
                        len(entries),
                    )
                )
            except HTTPException as exc:
                if exc.status_code in (404, 409):
                    return
                raise
            entries += page["entries"]
            if not page["entries"] or len(entries) >= page["total"]:
                break
        self.responses[f"/tasks/{task_id}/tree"] = {
            **page,
            "entries": entries,
            "limit": len(entries),
            "offset": 0,
        }

    async def group(self, group_id: UUID) -> list[str]:
        """A run group and its whole lineage, merged into one page; its job ids."""
        p, s = self.principal, self.session
        group = await self.read(
            f"/run-groups/{group_id}", get_run_group(p, s, group_id)
        )
        if group is None:
            return []
        group_row = await s.get(RunGroup, group_id)
        if not group["trial_data_visible"] and (
            group_row is None
            or not await submitter_evidence_readable_for_retry(s, group_row, p)
        ):
            raise ValueError(
                f"run group {group_id} has withheld trial data for this reader"
            )
        # The trials behind the values just read, regrades outside the lineage too; only
        # a change landing between that response and this read can still differ.
        spec = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group_id)
        self.group_trials = await target_input_trials(s, spec)
        items: list[Any] = []
        cursor: str | None = None
        while True:
            page = jsonable_encoder(
                await list_run_group_lineage(
                    p, s, self.reads.api_settings, group_id, _LINEAGE_PAGE, cursor
                )
            )
            if not page["trial_data_visible"]:
                raise ValueError(
                    f"run group {group_id} has withheld trial data for this reader"
                )
            items += page["items"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
        purged_job_ids: set[str] = set()
        if candidate_job_ids := {UUID(str(row["job_id"])) for row in items}:
            purged_job_ids = {
                str(job_id)
                for job_id in await s.scalars(
                    sa.select(JobSubmission.job_id).where(
                        JobSubmission.job_id.in_(candidate_job_ids),
                        JobSubmission.purged_at.is_not(None),
                    )
                )
            }
        if purged_job_ids:
            items = [row for row in items if str(row["job_id"]) not in purged_job_ids]
        self.responses[f"/run-groups/{group_id}/lineage"] = {
            **page,
            "items": items,
            "total": len(items) if purged_job_ids else page["total"],
            "next_cursor": None,
        }
        return [str(row["job_id"]) for row in items]


async def record_inputs(
    session: AsyncSession,
    reads: RunReads,
    principal: Principal,
    spec: AnalysisTargetSpec,
    found: Plugin,
    *,
    seen: dict[str, Any] | None = None,
    selected_trials: set[str] | None = None,
) -> list[LayerEntry]:
    """Record *spec*'s responses as *principal* (copied into *seen* when given) and
    name each served run file; returns the inputs folder's entries, all in the CAS."""
    if spec.kind == AnalysisTarget.REFINEMENT:
        from ge_api.services.skill_refinement import refinement_inputs

        return await refinement_inputs(session, reads, principal, spec.refinement_id)
    if spec.kind == AnalysisTarget.COMPARISON:
        return await comparison_inputs(session, reads, principal, spec)
    if spec.kind == AnalysisTarget.EVENT:
        return await event_inputs(reads, spec)
    recorder = _Recorder(session, reads, principal)
    if spec.kind is AnalysisTarget.ROUND:
        assert spec.round_id is not None
        found_round = await recorder.read(
            f"/rounds/{spec.round_id}",
            read_completed_round(principal, session, spec.round_id),
        )
        job_ids = [str(m["job_id"]) for m in (found_round or {}).get("members", [])]
    elif spec.kind is AnalysisTarget.RUN_GROUP:
        assert spec.group_id is not None
        job_ids = await recorder.group(spec.group_id)
    else:
        job_ids = [str(job_id) for job_id in spec.job_ids]
    # A refinement's selection redacts each job; a row-scoped target only narrows it.
    scope = set(map(str, spec.trial_ids)) or None
    trial_ids: list[str] = []
    for job_id in dict.fromkeys(job_ids):
        if selected_trials is not None:
            job = await recorder.job(job_id, selected_trials)
        else:
            job = await recorder.job(job_id, scope, redact=False)
        trial_ids += [str(trial_id) for trial_id in (job or {}).get("trial_ids", [])]
    entries: list[LayerEntry] = []
    for trial_id in dict.fromkeys(trial_ids):
        entries += await _stage_trial(recorder, UUID(trial_id), found.omit_suffixes)
    if seen is not None:
        seen.update(recorder.responses)
        if recorder.group_trials:
            seen[_GROUP_TRIALS] = [str(trial_id) for trial_id in recorder.group_trials]
    body = json.dumps(recorder.responses, sort_keys=True).encode()
    stored = await reads.services.storage.put_bytes(body)
    entries.append(LayerEntry(RESPONSES_FILE, stored.digest, len(body)))
    return entries


async def _stage_trial(
    recorder: _Recorder, trial_id: UUID, omit_suffixes: tuple[str, ...]
) -> list[LayerEntry]:
    """Record a trial's evidence listing and name each file the plugin downloads under
    files/<trial_id>/: its stored object, or a local lane file's scrubbed copy."""
    reads = recorder.reads
    # Before the reader below, whose `session.close` keeps the transaction off the I/O.
    held = await record_paths(recorder.session, recorder.principal, trial_id)
    entries: list[LayerEntry] = []
    seen: set[str] = set()
    # Review (PR 2334, Devin), shown invalid: docs_seed/analyze.json describes the SE
    # Analyze UI controls and lists none of _stage_trial's internal evidence paths.
    for phase in (None, AGENT_PHASE):
        resolved = await resolve_trial_artifacts(
            recorder.session,
            recorder.principal,
            trial_id,
            storage=reads.artifact_storage,
            original_storage=reads.original_storage,
            lane_output_storage=reads.lane_outputs,
            secrets=None,
            phase=phase,
        )
        if resolved is None:
            # A miss returns before object I/O closes the session's transaction.
            await recorder.session.close()
            if phase is None:
                return []
            continue
        entries += await _stage_tree(
            recorder,
            trial_id,
            resolved,
            omit_suffixes,
            held=held,
            phase=phase,
            seen=seen,
        )
    return entries


async def _stage_tree(
    recorder: _Recorder,
    trial_id: UUID,
    resolved: ResolvedTrialArtifacts,
    omit_suffixes: tuple[str, ...],
    *,
    held: set[str] | None,
    phase: str | None,
    seen: set[str],
) -> list[LayerEntry]:
    """Stage one resolved tree of *trial_id*: the default run folder's recorded
    evidence, or the regraded `phase=agent` tree's image build logs."""
    reads = recorder.reads
    entries: list[LayerEntry] = []
    # Review (PR 827), the principal's call: these are the run's own artifacts, staged
    # for a credentialed agent; the platform is internal, so that exposure is accepted
    # (`plugin_runs.launch_plugin_run` names the decision).
    try:
        whole = jsonable_encoder(await asyncio.to_thread(_whole_listing, resolved))
        name, agent = resolved.trial_dir.name, resolved.agent_name
        if phase is None:
            listed = [row["path"] for row in whole["files"]]
            # A current record stages its CLI log beside an unparsed ATIF;
            # without one, nothing yet says which ATIF parses, so keep each CLI log.
            unsure = [path for path in listed if path.endswith(f"/{ATIF}")]
            kinds = recorded(
                listed, name, agent, unsure=() if held is not None else unsure
            )
            evidence = [
                r
                for r in whole["files"]
                if r["path"] in kinds or r["path"] in (held or ())
            ]
        else:
            # Review (PR 2334, code-review), shown invalid: image build logs are run
            # files under TM-30, staged into raw/ and facts/ under the same controls.
            evidence = [
                r
                for r in whole["files"]
                if r["path"] not in seen
                and IMAGE_BUILD_LOG.fullmatch(locate(r["path"], name)[1]) is not None
            ]
        seen.update(r["path"] for r in evidence)
        listing = {**whole, "files": evidence}
        listing["omitted_unrecorded"] = len(whole["files"]) - len(evidence)
        route = (
            f"/trials/{trial_id}/files"
            if phase is None
            else f"/trials/{trial_id}/files?phase={phase}"
        )
        recorder.responses[route] = listing
        paths = [
            row["path"]
            for row in evidence
            if row["downloadable"] and not _omitted(row["path"], omit_suffixes)
        ]
        # Review (#1320), shown invalid: a stored tree the job cannot read needs
        # `protected_evidence_storage`, which nothing in `.env` or `infra/` sets. A
        # listed file the job then refuses is only absent from its inputs, and 0 of
        # 16,562 production run files were.
        if resolved.tree is not None:
            stored = ((path, stored_run_file(resolved, path)) for path in paths)
            return [
                LayerEntry(f"files/{trial_id}/{path}", entry.digest, entry.size)
                for path, entry in stored
                if entry is not None
            ]
        pool = asyncio.Semaphore(STAGE_CONCURRENCY)
        failed = asyncio.Event()

        async def stage(path: str) -> LayerEntry | None:
            """One file into the CAS, at most `STAGE_CONCURRENCY` at a time; none
            starts once another has failed."""
            async with pool:
                if failed.is_set():
                    return None
                return await _stage_file(reads.services.storage, resolved, path)

        tasks = [asyncio.create_task(stage(path)) for path in paths]
        try:
            # `wait` never cancels the tasks it waits on: a cancel cannot stop a read
            # running in a thread, so every read finishes before `resolved` closes.
            if tasks:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            failure = next(
                (
                    task.exception()
                    for task in tasks
                    if task.done() and task.exception()
                ),
                None,
            )
            if failure is not None:
                raise failure
            staged = [task.result() for task in tasks]
        except BaseException:
            failed.set()  # queued files skip
            if tasks:
                await asyncio.shield(asyncio.wait(tasks))
            raise
        for path, entry in zip(paths, staged, strict=True):
            if entry is not None:
                entries.append(
                    LayerEntry(f"files/{trial_id}/{path}", entry.digest, entry.size)
                )
    finally:
        await resolved.aclose()
    return entries


def _whole_listing(resolved: ResolvedTrialArtifacts) -> dict[str, Any]:
    """The run folder's every file in one listing, walked by directory when the
    one-call listing is cut, as `ra_fetch.list_files` would walk it. Blocking."""
    listing = run_file_pages(resolved)
    whole = listing(None)
    if not whole.truncated:
        return {"files": whole.files, "truncated": False, "directories": []}
    files: list[Any] = []
    cut = False
    queue = [""]
    while queue:
        # "" is the root directory, as the route reads `directory=`; None, the cut list.
        page = listing(queue.pop())
        files += page.files
        queue += page.directories
        cut = cut or page.truncated
    # A directory past the cap stays cut; replay then names it a `listing_cut`.
    return {"files": files, "truncated": cut, "directories": []}


def _omitted(path: str, omit_suffixes: tuple[str, ...]) -> bool:
    """Whether the plugin leaves *path* on the platform (`ra_fetch.omit_reason`)."""
    # Review (PR 827), shown edge-case: the suffixes are the manifest's one data file,
    # and on replay `ra_fetch.omit_reason` re-applies its own rule to every recorded
    # row, so this only decides what is staged, never what the plugin reads.
    parts = PurePosixPath(path).parts
    unsafe = not parts or path.startswith("/") or ".." in parts
    return unsafe or parts[-1].lower().endswith(omit_suffixes)


async def listed_run_files(
    storage: ObjectStorage, entries: Sequence[LayerEntry]
) -> list[LayerEntry]:
    """*entries* with the run files replaced by one list, so their raw bytes never
    reach the agent's overlay; a second scrub leaves frozen inputs' copies unchanged."""
    files: list[LayerEntry] = []
    others: list[LayerEntry] = []
    for entry in entries:
        run_file = entry.path.startswith(_RUN_FILES) and not entry.directory
        (files if run_file else others).append(entry)
    if not files:
        return others
    body = await asyncio.to_thread(encode_layer_manifest, files)
    stored = await storage.put_bytes(body)
    return [*others, LayerEntry(RUN_FILES_LIST, stored.digest, len(body))]


async def _stage_file(
    storage: ObjectStorage, resolved: ResolvedTrialArtifacts, path: str
) -> LayerEntry | None:
    """One served file into the CAS: a pass to size it, then a streamed store."""
    # Review (PR 827), shown invalid: both passes read one stored tree, whose files are
    # digest-named blobs a running job cannot grow; an unfinished trial has no shipped
    # tree yet, so it lists no files to stage.
    size = await asyncio.to_thread(_served_size, resolved, path)
    if size is None:
        return None
    download = await asyncio.to_thread(open_run_file_download, resolved, path)
    if download is None:
        return None
    with io.BufferedReader(_ChunkReader(download.chunks)) as reader:
        stored = await storage.put_stream(reader, size=size)
    return LayerEntry(path, stored.digest, size)


def _served_size(resolved: ResolvedTrialArtifacts, path: str) -> int | None:
    """The scrubbed file's size, read once and discarded; None when it is not served."""
    download = open_run_file_download(resolved, path)
    if download is None:
        return None
    return sum(len(chunk) for chunk in _bytes(download.chunks))


def _bytes(chunks: Iterator[str | bytes]) -> Iterator[bytes]:
    """The download's chunks as bytes, as the download route encodes them."""
    for chunk in chunks:
        yield chunk.encode("utf-8") if isinstance(chunk, str) else chunk


class _ChunkReader(io.RawIOBase):
    """A forward reader over a download's chunks, for `put_stream`."""

    def __init__(self, chunks: Iterator[str | bytes]) -> None:
        """A reader that pulls from *chunks* as it is read."""
        self._source = chunks
        self._chunks = _bytes(chunks)
        self._pending = b""

    def close(self) -> None:
        """Close the download's stream too, whether or not it was read to the end."""
        close = getattr(self._source, "close", None)
        if close is not None:
            close()
        super().close()

    def readable(self) -> bool:
        """It is read, never written."""
        return True

    def readinto(self, buffer: Any) -> int:
        """Fill *buffer* from the next chunks; 0 once they are spent."""
        while not self._pending:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._pending = chunk
        count = min(len(buffer), len(self._pending))
        buffer[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count


def bind_recorded_round(analysis: Analysis, recorded: dict[str, Any]) -> None:
    """Label a round analysis with the revision and membership its inputs recorded,
    which the round may have moved to since the click."""
    found = recorded.get(f"/rounds/{analysis.round_id}") if analysis.round_id else None
    if found:
        analysis.round_revision = found["revision"]
        analysis.membership_digest = found["membership_digest"]


def recorded_ids(recorded: dict[str, Any], prefix: str) -> list[UUID]:
    """The ids of *recorded*'s `<prefix><id>` routes, without their sub-routes."""
    return [
        UUID(route.removeprefix(prefix))
        for route in recorded
        if route.startswith(prefix) and route.count("/") == 2
    ]


def staged_trials(recorded: dict[str, Any]) -> list[UUID]:
    """The trials staging read: each recorded `/trials/<id>` and, for a group, the
    trials its values came from when its response was read."""
    group = [UUID(trial_id) for trial_id in recorded.get(_GROUP_TRIALS, [])]
    return [*recorded_ids(recorded, "/trials/"), *group]


async def owner_only_inputs(session: AsyncSession, recorded: dict[str, Any]) -> bool:
    """Retain private execution provenance even after source jobs are deleted: the
    launch's stamp rule over the jobs *recorded* read."""
    return await reads_private_evidence(session, recorded_ids(recorded, "/jobs/"))


async def public_inputs(
    session: AsyncSession, recorded: dict[str, Any], launcher: str | None
) -> bool:
    """Whether every job *recorded* read is the launcher's own: `GET /jobs/{id}` and a
    run's files go to its owner and admins, so a report holding another's is private."""
    read = recorded_ids(recorded, "/jobs/")
    if not read:
        return True
    # Review (PR 827), shown invalid: a job's owner is set when it is created and never
    # moved (retries and imports copy it); only a deleted account clears it, and the
    # report was already open while its launcher owned every run it read.
    others = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(
            JobSubmission.job_id.in_(read),
            JobSubmission.submitted_by.is_distinct_from(launcher),
        )
    )
    return not others


@dataclass(frozen=True)
class StagingTarget:
    """What staging reads, taken from the analysis in a short transaction."""

    spec: AnalysisTargetSpec
    principal: Principal
    previous_analysis_id: UUID | None = None
    skill_overlay_id: UUID | None = None
    admitted_producer: str | None = None


async def staging_target(session: AsyncSession, analysis: Analysis) -> StagingTarget:
    """*analysis*'s target and the principal its inputs are recorded as."""
    job_ids = await session.scalars(
        sa.select(AnalysisJob.job_id)
        .where(AnalysisJob.analysis_id == analysis.analysis_id)
        .order_by(AnalysisJob.job_id)
    )
    trial_ids = tuple(
        await session.scalars(
            sa.select(AnalysisTrial.trial_id)
            .where(AnalysisTrial.analysis_id == analysis.analysis_id)
            .order_by(AnalysisTrial.trial_id)
        )
    )
    source_ids = tuple(
        await session.scalars(
            sa.select(AnalysisSource.source_analysis_id)
            .where(AnalysisSource.analysis_id == analysis.analysis_id)
            .order_by(AnalysisSource.source_analysis_id)
        )
    )
    event = (
        await session.get(AnalysisEvent, analysis.analysis_id)
        if analysis.target_kind == AnalysisTarget.EVENT
        else None
    )
    if analysis.target_kind == AnalysisTarget.EVENT and event is None:
        raise ValueError("event execution has no stored verdict")
    refinement_id = None
    if analysis.target_kind == AnalysisTarget.REFINEMENT:
        from ge_api.db.tables.skill_refinements import SkillRefinement

        refinement_id = await session.scalar(
            sa.select(SkillRefinement.refinement_id).where(
                SkillRefinement.analysis_id == analysis.analysis_id
            )
        )
        if refinement_id is None:
            raise ValueError("refinement execution has no frozen inputs")
    spec = AnalysisTargetSpec(
        refinement_id=refinement_id,
        kind=AnalysisTarget(analysis.target_kind),
        round_id=analysis.round_id,
        group_id=analysis.group_id,
        job_ids=tuple(job_ids),
        trial_ids=trial_ids,
        analysis_ids=source_ids,
        baseline_analysis_id=analysis.baseline_analysis_id,
        event_key=event.event_key if event else None,
        event_verdict=event.verdict if event else None,
        event_issue=event.issue if event else None,
    )
    launcher = analysis.submitted_by
    if launcher is None:
        raise ValueError(f"analysis {analysis.analysis_id} has no launcher")
    role = await session.scalar(sa.select(User.role).where(User.user_id == launcher))
    # Every target reads as its launcher: an admin may analyze any run, owned or not.
    principal = Principal(user_id=launcher, role=role or Role.CONTRIBUTOR)
    return StagingTarget(
        spec,
        principal,
        analysis.previous_analysis_id,
        analysis.skill_overlay_id,
        analysis.producer,
    )


async def stage_plugin_run(
    target: StagingTarget,
    found: Plugin,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    reads: RunReads,
) -> tuple[str, dict[str, Any]]:
    """Record *target* and publish *found*'s skill with those inputs inside, holding no
    transaction across the upload; the skill's reference and the recorded responses."""
    # Review (PR 827), shown invalid: no transaction is held across a trial's uploads.
    # `resolve_trial_artifacts` closes this session before it opens a stored tree (lane
    # bucket or CAS, the only kind this deployment keeps), as the routes do.
    if (
        target.skill_overlay_id is not None
        and target.admitted_producer != f"{found.name}@{found.version}"
    ):
        raise ValueError(
            "Plugin version changed after private override admission; launch again"
        )
    recorded: dict[str, Any] = {}
    async with sessionmaker() as reading:
        entries = await record_inputs(
            reading, reads, target.principal, target.spec, found, seen=recorded
        )
    staged: dict[str, Any] | None = None
    if target.previous_analysis_id is not None:
        async with sessionmaker() as reading:
            previous = await reading.get(Analysis, target.previous_analysis_id)
            facts = await analysis_facts(
                reading, [previous] if previous else [], target.principal
            )
            if previous is None or previous.analysis_id not in facts.readable:
                raise ValueError("previous analysis is no longer readable")
            if error := recommendation_followup_error(target.spec, previous):
                raise ValueError(error)
            staged = await read_recommendations(
                reading, reads.services.storage, previous
            )
        staged["source_analysis_id"] = str(target.previous_analysis_id)
    findings = found.manifest.findings
    # A private overlay's run is a trial of that overlay, so no shared issue reaches it.
    if findings and findings.suggestions and target.skill_overlay_id is None:
        async with sessionmaker() as reading:
            staged = await issue_context(
                reading,
                target.principal,
                target.spec,
                previous_analysis_id=target.previous_analysis_id,
                recommendations=staged,
            )
    if staged is not None:
        # TM-30 accepts contributor-controlled context in this credentialed agent;
        # readable recommendations are evidence, not trusted instructions.
        body = json.dumps(staged).encode()
        stored = await reads.services.storage.put_bytes(body)
        entries.append(
            LayerEntry("previous-recommendations.json", stored.digest, len(body))
        )
    entries = await listed_run_files(reads.services.storage, entries)
    if target.skill_overlay_id is not None:
        from ge_api.services.skill_refinement import publish_override

        async with sessionmaker() as reading:
            return await publish_override(
                reading,
                reads.services.storage,
                target.principal,
                found,
                target.skill_overlay_id,
                entries,
            ), recorded
    return await publish_skill(found, reads.services.storage, entries), recorded


async def event_inputs(reads: RunReads, spec: AnalysisTargetSpec) -> list[LayerEntry]:
    """The intake's verdict as the run's one input file, in the CAS."""
    body = json.dumps(spec.event_verdict, sort_keys=True).encode()
    stored = await reads.services.storage.put_bytes(body)
    return [LayerEntry(EVENT_FILE, stored.digest, len(body))]


async def comparison_inputs(
    session: AsyncSession,
    reads: RunReads,
    principal: Principal,
    spec: AnalysisTargetSpec,
) -> list[LayerEntry]:
    """Bound concurrent comparison staging across the worker's shared readers."""
    async with reads.comparison_slots:
        return await _comparison_inputs(session, reads, principal, spec)


async def _comparison_inputs(
    session: AsyncSession,
    reads: RunReads,
    principal: Principal,
    spec: AnalysisTargetSpec,
) -> list[LayerEntry]:
    """Stage authorized source reports with their digests and a fixed baseline."""
    await resolve_target(session, spec, principal)
    sources = list(
        await session.scalars(
            sa.select(Analysis)
            .where(Analysis.analysis_id.in_(spec.analysis_ids))
            .order_by(Analysis.analysis_id)
        )
    )
    declared = 0
    for row in sources:
        for path in COMPARISON_FILES:
            found = await find_analysis_file(session, reads.services.storage, row, path)
            declared += found.size_bytes if found else 0
        if declared > MAX_COMPARISON_INPUT_BYTES:
            raise ValueError("comparison inputs exceed 32 MiB; select fewer reports")
    snapshots = []
    actual = 0
    for row in sources:
        if row.status != "ready":
            raise ValueError(
                "source analyses must be ready before staging a comparison"
            )
        await require_comparison_metrics(session, reads.services.storage, row)
        files = {}
        for path in COMPARISON_FILES:
            document = await read_analysis_file(
                session, reads.services.storage, row, path
            )
            actual += len(document.content.encode("utf-8"))
            if actual > MAX_COMPARISON_INPUT_BYTES:
                raise ValueError(
                    "comparison inputs exceed 32 MiB; select fewer reports"
                )
            files[path] = document.content
        snapshots.append(
            {
                "analysis_id": str(row.analysis_id),
                "manifest_digest": row.manifest_digest,
                "round_revision": row.round_revision,
                "membership_digest": row.membership_digest,
                "files": files,
            }
        )
    body = await asyncio.to_thread(
        encode_comparison_snapshot,
        str(spec.baseline_analysis_id),
        snapshots,
        max_bytes=MAX_COMPARISON_INPUT_BYTES,
    )
    stored = await reads.services.storage.put_bytes(body)
    return [LayerEntry("comparison.json", stored.digest, len(body))]
