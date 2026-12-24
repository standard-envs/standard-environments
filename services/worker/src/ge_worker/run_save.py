"""Stream an ended workflow run's live batches into `atif/` and `run.json`."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, cast
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from harbor.models.trajectories.agent import Agent
from harbor.models.trajectories.final_metrics import FinalMetrics
from harbor.models.trajectories.step import Step
from harbor.models.trajectories.trajectory import Trajectory
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun, TraceSession
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_cli_core.scrubber import scrub
from ge_core.gcp_batch.objects import NamedObjectMissing, WorkflowSaveStore
from ge_core.live_relay import (
    workflow_batch_name,
    workflow_prefix,
    workflow_run_prefix,
)
from ge_core.live_trajectory import MAX_LIVE_STREAM_BYTES, LiveStepBatch

#: Schema version emitted for every streamed ATIF document (matches `Trajectory`).
ATIF_SCHEMA_VERSION = "ATIF-v1.8"
#: Longest file or folder name saved as it is; a disk takes at most 255 bytes.
MAX_SEGMENT_BYTES = 200


class RunChanged(Exception):
    """The run changed while its ATIF folder was being written, so retry it."""


class RunBusy(Exception):
    """Another worker is saving this run, so the ask waits for the next try."""


@dataclass(frozen=True, slots=True)
class _Seen:
    """Run and session snapshot compared before and after writing the folder."""

    run: Any
    sessions: list[Any]

    def batch_map(self) -> dict[str, int]:
        """Map each session UUID string to its recorded `last_batch`."""
        return {str(one.session_id): int(one.last_batch) for one in self.sessions}


@dataclass(frozen=True, slots=True)
class _SavedSession:
    """One session's streamed ATIF path, digest and step count."""

    session: Any
    atif: str
    sha256: str
    steps: int


@dataclass(slots=True)
class _MetricsTotals:
    """Running per-step metric sums accumulated while streaming one session."""

    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    has_prompt: bool = False
    has_completion: bool = False
    has_cached: bool = False

    def add(self, step: Step) -> None:
        """Fold one validated step's metrics into the running totals."""
        self.steps += 1
        metrics = step.metrics
        if metrics is None:
            return
        if metrics.prompt_tokens is not None:
            self.prompt_tokens += metrics.prompt_tokens
            self.has_prompt = True
        if metrics.completion_tokens is not None:
            self.completion_tokens += metrics.completion_tokens
            self.has_completion = True
        if metrics.cached_tokens is not None:
            self.cached_tokens += metrics.cached_tokens
            self.has_cached = True

    def finalize(self, session: Any) -> FinalMetrics:
        """Sum the steps' token kinds; the token total and cost are the session's own,
        as the page shows them, so an unpriced step leaves the cost blank here too."""
        extra: dict[str, Any] | None = None
        if session.total_tokens is not None:
            extra = {"total_tokens": int(session.total_tokens)}
        return FinalMetrics(
            total_steps=self.steps,
            total_prompt_tokens=self.prompt_tokens if self.has_prompt else None,
            total_completion_tokens=(
                self.completion_tokens if self.has_completion else None
            ),
            total_cached_tokens=self.cached_tokens if self.has_cached else None,
            total_cost_usd=session.estimated_cost_usd,
            extra=extra,
        )


def _safe_segment(value: str, suffix: str = "") -> str:
    """Percent-encode *value* (dots too) into one safe path segment, or hash it when
    long; the hash's own dot keeps that name apart from every encoded one."""
    name = quote(value, safe="-_").replace(".", "%2E")
    if len(name + suffix) > MAX_SEGMENT_BYTES:
        name = f"{hashlib.sha256(value.encode()).hexdigest()}.sha256"
    return name + suffix


def _atif_relpath(session: Any) -> str:
    """Relative path under the run folder for one session's ATIF document."""
    name = _safe_segment(session.cli_session_id, ".json")
    return f"atif/{_safe_segment(session.cli)}/{name}"


def _validate_step(raw_step: dict[str, Any], expected_step_id: int) -> Step:
    """Validate one step against Harbor's `Step` and `Trajectory` invariants."""
    step = Step.model_validate(raw_step)
    if step.step_id != expected_step_id:
        raise ValueError(f"expected step_id {expected_step_id}, got {step.step_id}")
    if step.observation is not None:
        call_ids = {tc.tool_call_id for tc in step.tool_calls or ()}
        for result in step.observation.results:
            if (
                result.source_call_id is not None
                and result.source_call_id not in call_ids
            ):
                raise ValueError(
                    f"source_call_id {result.source_call_id!r} missing from "
                    f"step {step.step_id} tool_calls"
                )
    return step


def _emit(writer: IO[str], digest: hashlib._Hash, text: str) -> None:
    """Write *text* to the stream and fold its UTF-8 bytes into *digest*."""
    writer.write(text)
    digest.update(text.encode("utf-8"))


def _write_batch_steps(
    store: WorkflowSaveStore,
    target: str,
    writer: IO[str] | None,
    digest: hashlib._Hash,
    totals: _MetricsTotals,
    session: Any,
    batch: LiveStepBatch,
    agent_version: str,
) -> IO[str] | None:
    """Validate and stream one batch's steps into *writer*, opening it on step 1."""
    opened = writer is None
    try:
        for raw_step in batch.steps:
            step = _validate_step(raw_step, totals.steps + 1)
            if writer is None:
                agent = Agent(
                    name=session.cli,
                    version=agent_version,
                    model_name=session.model_name or batch.model_name,
                )
                # Validate the envelope against `Trajectory` before emitting the header.
                Trajectory(
                    schema_version=ATIF_SCHEMA_VERSION,
                    session_id=session.cli_session_id,
                    agent=agent,
                    steps=[step],
                )
                writer = store.open_write(
                    target, content_type="application/json", atomic=True
                )
                agent_json = json.dumps(
                    agent.model_dump(exclude_none=True, mode="json"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                sid_json = json.dumps(session.cli_session_id, ensure_ascii=False)
                header = (
                    f'{{"schema_version":{json.dumps(ATIF_SCHEMA_VERSION)},'
                    f'"session_id":{sid_json},'
                    f'"agent":{agent_json},'
                    f'"steps":['
                )
                _emit(writer, digest, header)
            else:
                _emit(writer, digest, ",")
            step_json = json.dumps(
                step.model_dump(exclude_none=True, mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            _emit(writer, digest, step_json)
            totals.add(step)
    except BaseException:
        if opened and writer is not None:
            _close_writer(writer, True)
        raise
    return writer


def _close_writer(writer: IO[str], abort: bool) -> None:
    """Commit or abort *writer* using its context protocol (`BlobWriter`/local)."""
    if abort:
        writer.__exit__(RuntimeError, RuntimeError("aborted"), None)
    else:
        writer.__exit__(None, None, None)


async def _stream_session_atif(
    store: WorkflowSaveStore,
    owner: str,
    workflow_id: UUID,
    run: Any,
    session: Any,
    folder: str,
    held: Callable[[], Awaitable[None]],
) -> _SavedSession | str:
    """Stream one session's live batches into `atif/`; return saved info or error."""
    if session.last_batch < 1:
        return "no steps recorded"
    rel = _atif_relpath(session)
    target = folder + rel
    digest = hashlib.sha256()
    totals = _MetricsTotals()
    writer: IO[str] | None = None
    agent_version: str | None = None
    try:
        for number in range(1, int(session.last_batch) + 1):
            batch_name = workflow_batch_name(
                owner, workflow_id, run.lane, run.folder, session.session_id, number
            )
            raw = await store.read_prefix(batch_name, MAX_LIVE_STREAM_BYTES + 1)
            if len(raw) > MAX_LIVE_STREAM_BYTES:
                raise ValueError(f"batch {number} exceeds live stream size limit")
            batch = await asyncio.to_thread(LiveStepBatch.model_validate_json, raw)
            if agent_version is None and batch.agent_version:
                agent_version = batch.agent_version
            writer = await asyncio.to_thread(
                _write_batch_steps,
                store,
                target,
                writer,
                digest,
                totals,
                session,
                batch,
                agent_version or "unknown",
            )
        if writer is None:
            return "no steps recorded"
        final_metrics = totals.finalize(session)
        footer = (
            '],"final_metrics":'
            + json.dumps(
                final_metrics.model_dump(exclude_none=True, mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "}"
        )
        await asyncio.to_thread(_emit, writer, digest, footer)
        # Losing the lock here drops this file and keeps a newer save's. It can still
        # go while the close below uploads; the retry then repairs the file.
        await held()
        await asyncio.to_thread(_close_writer, writer, False)
        writer = None
    except (NamedObjectMissing, ValidationError, ValueError) as exc:
        if writer is not None:
            await asyncio.to_thread(_close_writer, writer, True)
        return scrub(str(exc) or type(exc).__name__)
    except BaseException:
        if writer is not None:
            await asyncio.to_thread(_close_writer, writer, True)
        raise
    return _SavedSession(
        session=session, atif=rel, sha256=digest.hexdigest(), steps=totals.steps
    )


async def _read(
    db: AsyncSession, workflow_id: UUID, run_id: UUID, *, lock: bool = False
) -> _Seen | None:
    """Read the run and its sessions; *lock* matches `remove_trace_folder` order."""
    runs = (
        sa.select(
            TraceFolder.name.label("workflow"),
            TraceRun.lane,
            TraceRun.name,
            TraceRun.folder,
            TraceRun.started_at,
            TraceRun.ended_at,
        )
        .join(TraceRun, TraceRun.workflow_id == TraceFolder.folder_id)
        .where(TraceRun.workflow_id == workflow_id, TraceRun.run_id == run_id)
    )
    sessions_query = (
        sa.select(
            TraceSession.session_id,
            TraceSession.cli,
            TraceSession.cli_session_id,
            TraceSession.parent_cli_session_id,
            TraceSession.seat,
            TraceSession.model_name,
            TraceSession.last_batch,
            TraceSession.step_count,
            TraceSession.total_tokens,
            TraceSession.estimated_cost_usd,
            TraceSession.started_at,
            TraceSession.ended_at,
        )
        .where(TraceSession.run_id == run_id)
        .order_by(TraceSession.started_at, TraceSession.session_id)
    )
    if lock:
        await db.scalar(
            sa.select(TraceFolder.folder_id)
            .where(TraceFolder.folder_id == workflow_id)
            .with_for_update(read=True, key_share=True)
        )
        runs = runs.with_for_update(key_share=True, of=TraceRun)
        sessions_query = sessions_query.with_for_update(read=True, key_share=True)
    run = (await db.execute(runs)).one_or_none()
    if run is None:
        return None
    sessions = list((await db.execute(sessions_query)).all())
    return _Seen(run, sessions)


def _existing_is_newer(data: bytes, seen: _Seen) -> bool:
    """True when an existing `run.json` already reflects a newer batch or session."""
    try:
        parsed = json.loads(data)
    except ValueError:
        return False
    batches = parsed.get("session_batches") if isinstance(parsed, dict) else None
    if not isinstance(batches, dict):
        return False
    current = seen.batch_map()
    for sid, count in batches.items():
        if not isinstance(sid, str) or type(count) is not int:
            continue
        if sid not in current or count > current[sid]:
            return True
    return False


def _file_matches_sha256(store: WorkflowSaveStore, name: str, expected: str) -> bool:
    """True when *name* streams bytes whose SHA-256 matches *expected*."""
    try:
        with store.open_read(name) as reader:
            digest = hashlib.sha256()
            while chunk := reader.read(1024 * 1024):
                digest.update(chunk)
    except NamedObjectMissing:
        return False
    return digest.hexdigest() == expected


def _reusable_sessions(data: bytes) -> dict[tuple[str, str], tuple[str, str, int, int]]:
    """Map `(cli, id)` to `(atif, sha256, batches, steps)` from `run.json`."""
    try:
        parsed = json.loads(data)
    except ValueError:
        return {}
    seats = parsed.get("seats") if isinstance(parsed, dict) else None
    if not isinstance(seats, list):
        return {}
    held: dict[tuple[str, str], tuple[str, str, int, int]] = {}
    for seat in seats:
        cli = seat.get("cli") if isinstance(seat, dict) else None
        entries = seat.get("sessions") if isinstance(seat, dict) else None
        if not isinstance(cli, str) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            sid, atif, digest = entry.get("id"), entry.get("atif"), entry.get("sha256")
            batches, steps = entry.get("batches"), entry.get("steps")
            if (
                isinstance(sid, str)
                and isinstance(atif, str)
                and isinstance(digest, str)
                and type(batches) is int
                and type(steps) is int
            ):
                held[(cli, sid)] = (atif, digest, batches, steps)
    return held


def _summary(
    seen: _Seen,
    workflow_id: UUID,
    saved: list[_SavedSession],
    reasons: list[dict[str, Any]],
) -> bytes | None:
    """Build `run.json` whenever any session has steps, else None."""
    stepped = [one for one in seen.sessions if int(one.step_count) > 0]
    if not saved and not stepped:
        return None
    seats: dict[tuple[str, str], dict[str, Any]] = {}
    for item in saved:
        one = item.session
        name = one.seat or one.cli
        seat = seats.setdefault(
            (name, one.cli),
            {"seat": name, "cli": one.cli, "model": one.model_name, "sessions": []},
        )
        entry: dict[str, Any] = {
            "id": one.cli_session_id,
            "atif": item.atif,
            "sha256": item.sha256,
            "batches": int(one.last_batch),
            "steps": item.steps,
        }
        if one.parent_cli_session_id is not None:
            entry["parent"] = one.parent_cli_session_id
        seat["sessions"].append(entry)
    for one in stepped:
        name = one.seat or one.cli
        seats.setdefault(
            (name, one.cli),
            {"seat": name, "cli": one.cli, "model": one.model_name, "sessions": []},
        )
    candidates = [item.session for item in saved] or stepped
    lead = next(
        (one for one in candidates if one.parent_cli_session_id is None), candidates[0]
    )
    return json.dumps(
        {
            "workflow": seen.run.workflow,
            "workflow_id": str(workflow_id),
            "lane": seen.run.lane,
            "folder": seen.run.folder,
            "run": seen.run.name,
            "session": lead.cli_session_id,
            "seats": list(seats.values()),
            "started_at": seen.run.started_at.isoformat(),
            "ended_at": seen.run.ended_at.isoformat(),
            "saved_at": datetime.now(UTC).isoformat(),
            "session_batches": seen.batch_map(),
            "without_atif": reasons,
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")


async def _cleanup_deleted(
    db: AsyncSession,
    store: WorkflowSaveStore,
    owner: str,
    workflow_id: UUID,
    folder: str | None,
) -> None:
    """Sweep the deleted run folder, or the whole workflow prefix if the folder went."""
    kept = await db.scalar(
        sa.select(TraceFolder.folder_id).where(TraceFolder.folder_id == workflow_id)
    )
    await db.commit()
    if kept is None:
        await store.delete_prefix(workflow_prefix(owner, workflow_id))
    elif folder is not None:
        await store.delete_prefix(folder)


async def _requeue(db: AsyncSession, subject: str) -> None:
    """Insert a fresh save ask so a concurrent drain cannot drop a needed retry."""
    db.add(GatewayCallWork(kind="workflow", subject=subject))
    await db.commit()


@contextlib.asynccontextmanager
async def _run_lock(
    db: AsyncSession, subject: str
) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """Hold this run's save lock on an autocommit connection of its own and yield its
    check, so workers save a run in turn; `RunBusy` when another one holds it."""
    key = {"k": f"ge:workflow-run-save:{UUID(json.loads(subject)[2])}"}
    engine = cast(AsyncEngine, db.bind).execution_options(isolation_level="AUTOCOMMIT")
    async with engine.connect() as connection:
        if not await connection.scalar(
            sa.text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"), key
        ):
            raise RunBusy("another worker is saving this workflow run")

        async def held() -> None:
            """Raise once the connection is gone, as Postgres frees its lock with it."""
            await connection.execute(sa.text("SELECT 1"))

        try:
            yield held
        finally:
            try:
                await connection.execute(
                    sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), key
                )
            except Exception:
                # The lock went with its connection, so another worker may have saved
                # this run meanwhile and deleted the ask both of them read.
                await db.rollback()
                await _requeue(db, subject)
                raise


async def settle_run_save(
    db: AsyncSession, subject: str, store: WorkflowSaveStore
) -> None:
    """Save an ended run, or sweep a deleted one, while no other worker does."""
    async with _run_lock(db, subject) as held:
        await _save_run(db, subject, store, held)


async def _save_run(
    db: AsyncSession,
    subject: str,
    store: WorkflowSaveStore,
    held: Callable[[], Awaitable[None]],
) -> None:
    """Stream an ended run's live batches into `atif/` and write `run.json` last."""
    owner, workflow, run = json.loads(subject)
    workflow_id, run_id = UUID(workflow), UUID(run)
    seen = await _read(db, workflow_id, run_id)
    if seen is None:
        await _cleanup_deleted(db, store, owner, workflow_id, None)
        return
    await db.commit()
    if seen.run.ended_at is None:
        return

    folder = workflow_run_prefix(owner, workflow_id, seen.run.lane, seen.run.folder)
    done = f"{folder}run.json"
    existing = await store.read_versioned(done)
    if existing is not None and _existing_is_newer(existing[0], seen):
        return
    version = None if existing is None else existing[1]
    reusable = {} if existing is None else _reusable_sessions(existing[0])

    saved: list[_SavedSession] = []
    reasons: list[dict[str, Any]] = []
    for one in seen.sessions:
        rel = _atif_relpath(one)
        prior = reusable.get((one.cli, one.cli_session_id))
        if (
            prior is not None
            and prior[0] == rel
            and prior[2] == int(one.last_batch)
            and await asyncio.to_thread(
                _file_matches_sha256, store, folder + rel, prior[1]
            )
        ):
            saved.append(
                _SavedSession(
                    session=one, atif=prior[0], sha256=prior[1], steps=prior[3]
                )
            )
            continue
        outcome = await _stream_session_atif(
            store, owner, workflow_id, seen.run, one, folder, held
        )
        if isinstance(outcome, _SavedSession):
            saved.append(outcome)
        else:
            reasons.append(
                {"session": one.cli_session_id, "cli": one.cli, "reason": outcome}
            )

    now = await _read(db, workflow_id, run_id)
    if now is None:
        await _cleanup_deleted(db, store, owner, workflow_id, folder)
        return
    await db.commit()
    if now.run.ended_at is None:
        return
    if now != seen:
        await _requeue(db, subject)
        raise RunChanged("the workflow run changed while its ATIF was being written")

    summary = _summary(seen, workflow_id, saved, reasons)
    if summary is not None:
        await held()
        wrote = await store.write_versioned(done, summary, version)
        if not wrote:
            await _requeue(db, subject)
            raise RunChanged("run.json was replaced concurrently; retrying save")

    final = await _read(db, workflow_id, run_id, lock=True)
    if final is None:
        await db.rollback()
        await _cleanup_deleted(db, store, owner, workflow_id, folder)
        return
    if final != seen:
        await db.rollback()
        if final.run.ended_at is not None:
            await _requeue(db, subject)
            raise RunChanged("the workflow run changed while run.json was written")
        return
    await db.commit()
