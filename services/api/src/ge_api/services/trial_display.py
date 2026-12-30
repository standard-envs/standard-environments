"""Prepared lossless ATIF playback with bounded, independently readable steps."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    Trial,
    TrialDisplayChunk,
    TrialDisplayProjection,
)
from ge_api.services.actor_metrics import actor_pass, save_actor_rows
from ge_api.services.actor_parts import actor_rows
from ge_api.services.display_limits import bounded_json_size
from ge_api.services.job_logs import (
    build_run_scrubber_with_fingerprint,
    credential_scrubber,
)
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.trace_metrics import (
    authorized_trial,
    finished_trial,
)
from ge_api.services.trace_metrics import (
    source_revision as trace_source_revision,
)
from ge_api.services.transcript_projection import run_in_projection_slot
from ge_api.services.trial_artifacts import (
    AGENT_PHASE,
    ResolvedTrialArtifacts,
    locate_trial_artifacts,
    projection_eligible,
    read_sealed_trajectory,
    read_single_step_transcript_source,
    read_trajectory_metrics_source,
    trial_is_team,
    with_agent_tree,
)
from ge_cli_core.job_history import (
    DEFAULT_ARTIFACT as DEFAULT_ARTIFACT,
)
from ge_cli_core.job_history import (
    artifact_step_name as artifact_step_name,
)
from ge_cli_core.job_history import (
    valid_artifact_path as valid_artifact_path,
)
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_cli_core.team import TEAM_HARNESS, is_seat_trace
from ge_core.harbor.team_evidence import step_records
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

PROJECTOR_VERSION = 2
SCRUB_VERSION = 3
CHUNK_BYTES = 128 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_PLAYBACK_BYTES = 64 * 1024 * 1024
MAX_PLAYBACK_CHUNKS = 4096
MAX_TRIAL_BYTES = 128 * 1024 * 1024
INSERT_BATCH_CHUNKS = 32
MAX_PREPARATION_ATTEMPTS = 5
#: The `final_metrics` of each file a document was read from.
Sealed = tuple[dict[str, Any] | None, ...]
#: Shown an artifact's path, the document read from it and its files' own totals.
Observer = Callable[[str, dict[str, Any], Sealed], None]
TERMINAL_RUN_STATUSES = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def trial_is_finished(trial: Trial, job: JobSubmission) -> bool:
    """Whether a trial has finished or its owning run reached any terminal outcome."""
    return trial.finished_at is not None or job.status in TERMINAL_RUN_STATUSES


def source_revision(
    trial: Trial, job: JobSubmission, *, is_team: bool | None = None
) -> str:
    """Revisit only team roots prepared before member discovery, which found the
    members of a trial with steps from v2 on."""
    source = trace_source_revision(trial, job)
    team = trial.agent_name == TEAM_HARNESS if is_team is None else is_team
    if team:
        version = 2 if step_records(trial.harbor_payload) else 1
        return hashlib.sha256(f"team-members-v{version}:{source}".encode()).hexdigest()
    return source


def display_revision(source: str, path: str, fingerprint: str) -> str:
    """Identify the source, selected artifact, projector, and exact scrub material."""
    return hashlib.sha256(
        json.dumps(
            [source, path, PROJECTOR_VERSION, SCRUB_VERSION, fingerprint]
        ).encode()
    ).hexdigest()


def utf8_fragments(text: str) -> list[str]:
    """Split a JSON step without truncation or invalid Unicode boundaries."""
    raw = text.encode("utf-8")
    parts = []
    offset = 0
    while offset < len(raw):
        end = min(offset + CHUNK_BYTES, len(raw))
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(raw[offset:end].decode("utf-8"))
        offset = end
    return parts or [""]


def playback_chunks(
    document: dict[str, Any], scrubber: Callable[[str], str]
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Scrub one bounded complete step at a time, then split without losing content."""
    bounded_json_size(document, MAX_PLAYBACK_BYTES)
    if not isinstance(document.get("steps"), list):
        raise ValueError("invalid_trajectory")

    def mask(value: str) -> str:
        """Apply owner credentials and the shared scrubber before fragmentation."""
        return scrub(scrubber(value))

    source_metadata = {key: value for key, value in document.items() if key != "steps"}
    bounded_json_size(source_metadata, MAX_METADATA_BYTES)
    metadata = scrub_structure(source_metadata, mask)
    metadata["step_count"] = len(document["steps"])
    metadata_bytes = bounded_json_size(metadata, MAX_METADATA_BYTES)
    chunks: list[dict[str, Any]] = []
    total = 0
    for step_index, step in enumerate(document["steps"]):
        masked = scrub_structure(step, mask)
        bounded_json_size(masked, MAX_PLAYBACK_BYTES - metadata_bytes - total)
        text = json.dumps(masked, ensure_ascii=False, separators=(",", ":"))
        parts = utf8_fragments(text)
        total += len(text.encode("utf-8"))
        if len(chunks) + len(parts) > MAX_PLAYBACK_CHUNKS:
            raise TooLarge("display_limit")
        for part_index, content in enumerate(parts):
            chunks.append(
                dict(
                    chunk_index=len(chunks),
                    step_index=step_index,
                    part_index=part_index,
                    part_count=len(parts),
                    content=content,
                )
            )
    return metadata, chunks, total


def extract_playback(
    resolved: ResolvedTrialArtifacts,
    path: str,
    scrubber: Callable[[str], str],
    observe: Observer | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], int] | None:
    """The playback of one artifact; *observe* is shown the document it was read into,
    so nothing else decodes the file."""
    document, sealed = read_playback(resolved, path)
    if document is None:
        return None
    if observe is not None:
        # Review finding (an error here stops the transcript) shown invalid: none of
        # 19,699 damaged documents that the transcript takes raised one (2026-12-29).
        observe(path, document, sealed)
    return playback_chunks(document, scrubber)


def measure_playback(
    resolved: ResolvedTrialArtifacts,
    path: str,
    observe: Observer,
) -> None:
    """Show *observe* an artifact whose saved playback is already current."""
    # Review finding (a read error fails the job) shown invalid: the job is tried again
    # and the saved page still served, where a row stored as unread would stay.
    try:
        document, sealed = read_playback(resolved, path)
    except TooLarge:
        return
    if document is not None:
        observe(path, document, sealed)


def read_playback(
    resolved: ResolvedTrialArtifacts, path: str
) -> tuple[dict[str, Any] | None, Sealed]:
    """Reuse the general artifact reader and its single-step native transcript fold,
    with the totals each file sealed, which a combined step's document drops."""
    if is_seat_trace(path):
        member = read_trajectory_metrics_source(
            resolved, member_path=path, max_bytes=MAX_PLAYBACK_BYTES
        )
        return (
            (member.document, member.source_final_metrics)
            if member is not None
            else (None, ())
        )
    step_name = artifact_step_name(path)
    step_names = [step_name] if step_name else None
    sealed: Sealed = ()
    if path == "agent/root-trajectory.json":
        from ge_api.services.trial_artifacts import read_root_trajectory_source

        source = read_root_trajectory_source(resolved, max_bytes=MAX_PLAYBACK_BYTES)
        document = source.document if source is not None else None
    elif step_names:
        source = read_trajectory_metrics_source(
            resolved, step_names=step_names, max_bytes=MAX_PLAYBACK_BYTES
        )
        document = source.document if source is not None else None
        sealed = source.source_final_metrics if source is not None else ()
    else:
        document = read_sealed_trajectory(resolved, max_bytes=MAX_PLAYBACK_BYTES)
    if projection_eligible(resolved.agent_name) and (
        document is None or len(document.get("steps", [])) == 1
    ):
        fold_dir = (
            resolved.trial_dir / "steps" / step_names[0]
            if step_names
            else resolved.trial_dir
        )
        projected = read_single_step_transcript_source(
            fold_dir, resolved.agent_name, resolved.tree, max_bytes=MAX_PLAYBACK_BYTES
        )
        if projected is not None:
            document = {
                **(document or {}),
                **{key: value for key, value in projected.items() if value is not None},
            }
            sealed = ()
    return document, sealed


async def enqueue_display(
    session: AsyncSession,
    *,
    trial_id: UUID | None = None,
    task_id: UUID | None = None,
    retry_failed: bool = False,
) -> bool:
    """Return whether preparation was queued without resetting an active lease."""
    column = "trial_id" if trial_id is not None else "task_id"
    statement = insert(DisplayProjectionJob).values(**{column: trial_id or task_id})
    if retry_failed:
        statement = statement.on_conflict_do_update(
            index_elements=[column],
            index_where=sa.text(f"{column} IS NOT NULL"),
            set_={
                "available_at": sa.func.now(),
                "attempts": 0,
                "error": None,
                "generation": DisplayProjectionJob.generation + 1,
            },
            where=sa.and_(
                DisplayProjectionJob.error.is_not(None),
                DisplayProjectionJob.lease_id.is_(None),
            ),
        )
    else:
        statement = statement.on_conflict_do_nothing(
            index_elements=[column], index_where=sa.text(f"{column} IS NOT NULL")
        )
    return (
        await session.scalar(statement.returning(DisplayProjectionJob.job_id))
    ) is not None


def projection_response(
    row: TrialDisplayProjection | None, *, state: str | None = None
) -> dict[str, Any]:
    """Return metadata only; step message bodies are paged separately."""
    return {
        "state": state or (row.state if row else "pending"),
        "revision": row.revision if row else None,
        "metadata": row.metadata_document
        if row and (state is None or state == "ready")
        else None,
        "chunk_count": row.chunk_count if row else 0,
        "total_bytes": row.total_bytes if row else 0,
        "reason": row.reason if row else None,
    }


def current_display(
    row: TrialDisplayProjection | None,
    trial: Trial,
    job: JobSubmission,
    *,
    is_team: bool | None = None,
) -> bool:
    """Reject old source identities and old projection or scrubbing rule versions."""
    return bool(
        row
        and row.source_revision == source_revision(trial, job, is_team=is_team)
        and row.projector_version == PROJECTOR_VERSION
        and row.scrub_version == SCRUB_VERSION
    )


def preserved_ready_display(row: TrialDisplayProjection | None) -> bool:
    """Whether *row* is a ready saved transcript on current projector/scrub rules."""
    # Review note (STA-115 Ruling 4): intentionally omits source_revision so a saved
    # ready transcript restored after an absent replacement stays readable in Zero+REST.
    return bool(
        row
        and row.state == "ready"
        and row.metadata_document is not None
        and row.projector_version == PROJECTOR_VERSION
        and row.scrub_version == SCRUB_VERSION
    )


async def read_display(
    session: AsyncSession, principal: Principal, trial_id: UUID, path: str
) -> dict[str, Any] | None:
    """Authorize against live source rows before reading any prepared content."""
    loaded = await authorized_trial(session, principal, trial_id)
    if loaded is None:
        return None
    is_team = await trial_is_team(session, loaded[0])
    row = await session.scalar(
        sa.select(TrialDisplayProjection)
        .where(
            TrialDisplayProjection.trial_id == trial_id,
            TrialDisplayProjection.artifact_path == path,
        )
        .with_for_update(read=True)
    )
    if not current_display(row, *loaded, is_team=is_team):
        if preserved_ready_display(row):
            return projection_response(row)
        root = await session.get(TrialDisplayProjection, (trial_id, DEFAULT_ARTIFACT))
        member = is_team and is_seat_trace(path)
        if row is None and (
            current_display(root, *loaded, is_team=is_team)
            or (not member and preserved_ready_display(root))
        ):
            preparing = await session.scalar(
                sa.select(DisplayProjectionJob).where(
                    DisplayProjectionJob.trial_id == trial_id,
                )
            )
            if preparing is not None and root and root.state != "failed":
                if (
                    preparing.error is not None
                    and preparing.lease_id is None
                    and preparing.attempts >= MAX_PREPARATION_ATTEMPTS
                ):
                    return {
                        **projection_response(None),
                        "state": "failed",
                        "reason": preparing.error,
                    }
                return projection_response(None)
            return {
                **projection_response(None),
                "state": root.state
                if root and root.state == "failed"
                else "unavailable",
                "reason": root.reason
                if root and root.state == "failed"
                else "artifact_absent",
            }
        scrub_row = row or root
        stale_version = scrub_row is not None and (
            scrub_row.projector_version != PROJECTOR_VERSION
            or scrub_row.scrub_version != SCRUB_VERSION
            or (
                bool(member)
                and scrub_row.source_revision == trace_source_revision(*loaded)
            )
        )
        await enqueue_display(session, trial_id=trial_id, retry_failed=stale_version)
        return projection_response(None)
    return projection_response(row)


async def read_chunks(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    path: str,
    revision: str,
    offset: int,
    limit: int,
) -> dict[str, Any] | None:
    """Authorize each page and read fragments from one consistent revision."""
    meta = await read_display(session, principal, trial_id, path)
    if meta is None:
        return None
    response: dict[str, Any] = {
        "state": meta["state"],
        "revision": meta["revision"],
        "chunks": [],
        "next_offset": None,
    }
    if meta["state"] != "ready" or meta["revision"] != revision:
        response["state"] = "pending" if meta["state"] == "ready" else meta["state"]
        return response
    rows = list(
        await session.scalars(
            sa.select(TrialDisplayChunk)
            .where(
                TrialDisplayChunk.trial_id == trial_id,
                TrialDisplayChunk.artifact_path == path,
                TrialDisplayChunk.revision == revision,
                TrialDisplayChunk.chunk_index >= offset,
            )
            .order_by(TrialDisplayChunk.chunk_index)
            .limit(limit)
        )
    )
    response["chunks"] = [
        {
            key: getattr(row, key)
            for key in (
                "chunk_index",
                "step_index",
                "part_index",
                "part_count",
                "content",
            )
        }
        for row in rows
    ]
    next_offset = offset + len(rows)
    response["next_offset"] = (
        next_offset if rows and next_offset < meta["chunk_count"] else None
    )
    return response


async def _still_asked(
    session: AsyncSession, trial_id: UUID, source: str, generation: int | None
) -> bool:
    """Lock the run and its request, and check that neither moved during a read."""
    current = await finished_trial(session, trial_id, lock=True)
    if (
        current is None
        or source_revision(*current, is_team=await trial_is_team(session, current[0]))
        != source
    ):
        # Non-purge source updates bump generation; purges drop the request.
        return False
    current_generation = await session.scalar(
        sa.select(DisplayProjectionJob.generation)
        .where(DisplayProjectionJob.trial_id == trial_id)
        .with_for_update()
    )
    return current_generation == generation


async def save_trial_display(
    session: AsyncSession,
    trial_id: UUID,
    secrets: SecretStore,
    *,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
) -> None:
    """Prepare every retained scope and publish each complete revision atomically."""
    loaded = await finished_trial(session, trial_id)
    if loaded is None or not trial_is_finished(*loaded):
        return
    trial, job = loaded
    is_team = await trial_is_team(session, trial)
    source = source_revision(trial, job, is_team=is_team)
    scrub_owner = job.submitted_by
    generation = await session.scalar(
        sa.select(DisplayProjectionJob.generation).where(
            DisplayProjectionJob.trial_id == trial_id
        )
    )
    built = await build_run_scrubber_with_fingerprint(
        session, secrets, job.job_id, build_scrubber=credential_scrubber
    )
    if built is None:
        raise OSError("credential_scrubber_unavailable")
    scrubber, fingerprint = built
    resolved = await locate_trial_artifacts(
        session,
        trial,
        storage=storage,
        original_storage=original_storage,
        lane_output_storage=lane_output_storage,
    )
    if resolved is None:
        existing_current = await session.scalar(
            sa.select(TrialDisplayProjection.trial_id)
            .where(
                TrialDisplayProjection.trial_id == trial_id,
                TrialDisplayProjection.source_revision == source,
                TrialDisplayProjection.state == "ready",
                TrialDisplayProjection.projector_version == PROJECTOR_VERSION,
                TrialDisplayProjection.scrub_version == SCRUB_VERSION,
            )
            .limit(1)
        )
        if existing_current is not None:
            return
        raise OSError("retained_artifacts_unavailable")
    try:
        existing_paths = list(
            await session.scalars(
                sa.select(TrialDisplayProjection.artifact_path).where(
                    TrialDisplayProjection.trial_id == trial_id,
                    TrialDisplayProjection.metadata_document.is_not(None),
                )
            )
        )
        actors = await actor_pass(
            session,
            trial,
            job,
            source,
            scrubber,
            f"{SCRUB_VERSION}:{fingerprint}",
            MAX_TRIAL_BYTES,
        )
        # Release the connection before queuing for a slot, as each extraction does.
        await session.close()
        # Review (2026-12-01, pass original_storage here too) does not hold: with a
        # phase, locate_trial_artifacts returns from the agent branch before it reads
        # original_storage, so passing it would change nothing.
        resolved, paths = await with_agent_tree(
            resolved,
            partial(
                locate_trial_artifacts,
                session,
                trial,
                storage=storage,
                lane_output_storage=lane_output_storage,
                phase=AGENT_PHASE,
            ),
        )
        listed = set(paths)
        paths = list(
            dict.fromkeys(
                [
                    DEFAULT_ARTIFACT,
                    "agent/root-trajectory.json",
                    *paths,
                    *existing_paths,
                ]
            )
        )
        for path in paths:
            if not valid_artifact_path(path):
                continue
            # A saved page of a seat or step that is gone is no part of the run.
            part = actors is not None and path in listed and actors.expect(path)
            observe = actors.observe if actors and part else None
            cached = await session.get(TrialDisplayProjection, (trial_id, path))
            revision = display_revision(source, path, fingerprint)
            if (
                cached
                and cached.revision == revision
                and cached.state == "ready"
                and current_display(cached, trial, job, is_team=is_team)
            ):
                if observe is not None:
                    await session.close()
                    await run_in_projection_slot(
                        partial(measure_playback, resolved, path, observe)
                    )
                continue
            await session.close()
            reason = None
            try:
                content = await run_in_projection_slot(
                    partial(extract_playback, resolved, path, scrubber, observe)
                )
            except TooLarge:
                content = None
                reason = "display_limit"
            if not await _still_asked(session, trial_id, source, generation):
                return
            current_row = await session.get(
                TrialDisplayProjection, (trial_id, path), populate_existing=True
            )
            if (
                content is None
                and reason is None
                and current_row is not None
                and current_row.metadata_document is not None
                and current_row.projector_version == PROJECTOR_VERSION
                and current_row.scrub_version == SCRUB_VERSION
            ):
                # Restore saved copy to ready without falsifying source_revision.
                if current_row.state != "ready":
                    current_row.state = "ready"
                    current_row.reason = None
                    await session.commit()
                continue
            metadata, chunks, total = content if content is not None else (None, [], 0)
            stored_bytes = await session.scalar(
                sa.select(
                    sa.func.coalesce(
                        sa.func.sum(
                            TrialDisplayProjection.total_bytes
                            + sa.func.octet_length(
                                sa.cast(
                                    TrialDisplayProjection.metadata_document, sa.Text
                                )
                            )
                        ),
                        0,
                    )
                ).where(
                    TrialDisplayProjection.trial_id == trial_id,
                    TrialDisplayProjection.artifact_path != path,
                )
            )
            metadata_bytes = (
                bounded_json_size(metadata, MAX_METADATA_BYTES) if metadata else 0
            )
            if (stored_bytes or 0) + total + metadata_bytes > MAX_TRIAL_BYTES:
                content, metadata, chunks, total = None, None, [], 0
                reason = "display_limit"
            await session.execute(
                sa.delete(TrialDisplayProjection).where(
                    TrialDisplayProjection.trial_id == trial_id,
                    TrialDisplayProjection.artifact_path == path,
                )
            )
            row = TrialDisplayProjection(
                trial_id=trial_id,
                artifact_path=path,
                revision=revision,
                source_revision=source,
                projector_version=PROJECTOR_VERSION,
                scrub_version=SCRUB_VERSION,
                scrub_fingerprint=fingerprint,
                scrub_owner_id=scrub_owner,
                scrub_generation=0,
                state="ready" if content is not None else "unavailable",
                metadata_document=metadata,
                chunk_count=len(chunks),
                total_bytes=total,
                reason=None
                if content is not None
                else reason or "trajectory_absent_or_refused",
            )
            session.add(row)
            await session.flush()
            for offset in range(0, len(chunks), INSERT_BATCH_CHUNKS):
                await session.execute(
                    sa.insert(TrialDisplayChunk),
                    [
                        {
                            "trial_id": trial_id,
                            "artifact_path": path,
                            "revision": revision,
                            **chunk,
                        }
                        for chunk in chunks[offset : offset + INSERT_BATCH_CHUNKS]
                    ],
                )
            await session.commit()
            del content, metadata, chunks
        if actors is not None:
            await session.close()
            rows = await run_in_projection_slot(partial(actor_rows, actors, resolved))
            if await _still_asked(session, trial_id, source, generation):
                await save_actor_rows(session, trial_id, rows)
                await session.commit()
    finally:
        await resolved.aclose()


async def retry_display(
    session: AsyncSession, principal: Principal, trial_id: UUID, path: str
) -> dict[str, Any] | None:
    """Explicitly restart failed preparation without letting polling reset retries."""
    loaded = await authorized_trial(session, principal, trial_id, lock=True)
    if loaded is None:
        return None
    is_team = await trial_is_team(session, loaded[0])
    row = await session.get(TrialDisplayProjection, (trial_id, path))
    current = current_display(row, *loaded, is_team=is_team)
    if current and row and row.state == "ready":
        return projection_response(row)
    queued = await enqueue_display(session, trial_id=trial_id, retry_failed=True)
    if not queued:
        return projection_response(row) if current else projection_response(None)
    if row and row.state != "ready":
        row.state = "pending"
        row.reason = None
    return projection_response(None)
