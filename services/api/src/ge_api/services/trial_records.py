"""A finished trial's trajectories, logs and grading output as rows, each file as
served to a reader; raw agent output beside an ATIF and retained outputs stay files."""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter
from collections.abc import Collection, Generator, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import replace
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    Trial,
    TrialRecord,
    TrialRecordFile,
    TrialRecordText,
    TrialStep,
)
from ge_api.db.tables.leaderboard_groups import LeaderboardGroup
from ge_api.services.job_logs import build_run_scrubber
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.trace_metrics import (
    authorized_trial,
    finished_trial,
    outline_row,
    refresh_stale,
    source_revision,
    stale_trial_ids,
    trajectory_harness,
)
from ge_api.services.transcript_projection import run_in_projection_slot
from ge_api.services.trial_artifacts import (
    IMAGE_BUILD_LOG,
    ResolvedTrialArtifacts,
    TrialFileRead,
    locate_trial_artifacts,
    open_run_file_download,
    run_file_pages,
    trajectory_parts,
    trial_has_team_members_sql,
    trial_is_team,
)
from ge_cli_core import file_scrub
from ge_cli_core.native_projection_registry import agent_log_name
from ge_cli_core.team import SEAT_PATH, TEAM_HARNESS
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: 3: an agent folder with no ATIF a copy can read also records its CLI's other logs.
RECORD_VERSION = 3
#: Only team records need a fresh copy for member trajectories and hub logs.
TEAM_RECORD_VERSION = 4
RECORD_VERSIONS = {TEAM_HARNESS: TEAM_RECORD_VERSION}
#: An agent folder's ATIF; a folder without one holds a run that failed.
ATIF = "agent/trajectory.json"
#: What a run file holds, by where it sits past its trial and step folders. The next
#: kind of file is a row here; the shapes come from 800 production trials on 2026-11-01.
RECORDED_PATHS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("trajectory", re.compile(re.escape(ATIF))),
    ("log", re.compile(rf"[^/]+\.log|exception\.txt|{IMAGE_BUILD_LOG.pattern}")),
    ("grading", re.compile(r"result\.json|verifier/.+")),
)
TEAM_PATHS = (
    *RECORDED_PATHS,
    ("trajectory", SEAT_PATH),
    (
        "log",
        re.compile(
            r"agent/(?:index|hub/(?:lifecycle|usage|catalog_status|messages|model_calls))\.json|agent/hub/events\.jsonl"
        ),
    ),
)
#: What else an agent folder with no ATIF records, at any depth: the logs, streams and
#: stderr a failed CLI leaves (pi sessions, opencode's log folder; 2026-11-03 survey).
FAILED_RUN_LOGS = re.compile(r"agent/.+\.(?:log|err|jsonl)")
# Review (PR 1428), shown invalid: no byte quota. These logs came to about 17 MiB over
# every failed trial (2026-11-03 survey), copies run two at a time, and the database may
# grow by the principal's rule; a cap waits for a measured need, as for every record.
#: Directories a recorded file can sit in, read one at a time: a whole-folder listing
#: stops at `MAX_RUN_FILES`, so thousands of retained outputs could hide a log.
_WALKED = re.compile(r"|steps|agent|verifier(?:/.+)?")
_STEP = re.compile(r"steps/([^/]+)(?:/(.*))?")
#: A trajectory's members kept beside its steps, as Task QA cites them.
TRAJECTORY_DETAILS = ("agent", "session_id", "final_metrics")
#: Characters of a log or grading file per row, never a limit on a file. A read finds
#: its chunks by this size, so a change to it bumps `RECORD_VERSION`.
TEXT_CHUNK_CHARS = 64 * 1024
#: Characters written per commit, so no copy holds a transaction or a file open whole.
BATCH_CHARS = 1024 * 1024
#: Trials a pass or a backfill copies at once: a version bump rewrites every record, and
#: a burst took this 2-vCPU Cloud SQL past 87% memory on 2026-10-30. Readers use files.
COPY_CONCURRENCY = 2
#: What one text read returns, and how much before a search hit it starts.
TEXT_WINDOW_CHARS = 24_000
SEARCH_LEAD_CHARS = 1_000

_Row = tuple[type, dict[str, Any]]


def _team_record_sql(
    trial_id: sa.SQLColumnExpression[UUID] | UUID,
    agent_name: sa.SQLColumnExpression[str] | str | None,
) -> sa.ColumnElement[bool]:
    """Single source of truth for team records: `team-harness` or persisted members."""
    has_members = trial_has_team_members_sql(trial_id)
    if isinstance(agent_name, str) or agent_name is None:
        return sa.true() if agent_name == TEAM_HARNESS else has_members
    return sa.or_(agent_name == TEAM_HARNESS, has_members)


def _extractor_version_sql(
    trial_id: sa.SQLColumnExpression[UUID] | UUID,
    agent_name: sa.SQLColumnExpression[str] | str | None,
) -> sa.ColumnElement[int]:
    """Current `TrialRecord.extractor_version` for *trial_id*/*agent_name* in SQL."""
    if isinstance(agent_name, str) and agent_name == TEAM_HARNESS:
        return sa.literal(TEAM_RECORD_VERSION)
    return sa.case(
        (_team_record_sql(trial_id, agent_name), TEAM_RECORD_VERSION),
        else_=RECORD_VERSION,
    )


def _extractor_version(agent_name: str | None, *, has_team_members: bool) -> int:
    """Pure Python mirror of `_extractor_version_sql` on the same two inputs."""
    return (
        TEAM_RECORD_VERSION
        if agent_name == TEAM_HARNESS or has_team_members
        else RECORD_VERSION
    )


def locate(path: str, trial_name: str) -> tuple[str | None, str]:
    """A run path's step, if any, and where it sits inside that step or the trial."""
    inner = "" if path == trial_name else path.removeprefix(f"{trial_name}/")
    step = _STEP.fullmatch(inner)
    return (step[1], step[2] or "") if step else (None, inner)


def record_kind(
    path: str, trial_name: str, agent_name: str = "", *, team: bool = False
) -> str | None:
    """What a run file records as, or None for a file that stays in storage alone."""
    inner = locate(path, trial_name)[1]
    paths = TEAM_PATHS if (team or agent_name == TEAM_HARNESS) else RECORDED_PATHS
    return next((kind for kind, shape in paths if shape.fullmatch(inner)), None)


def recorded(
    paths: Iterable[str],
    trial_name: str,
    agent_name: str,
    unreadable: Collection[str] = (),
    unsure: Collection[str] = (),
    *,
    team: bool = False,
) -> dict[str, str]:
    """The kind each of *paths* records as: `RECORDED_PATHS`, the CLI's logs in an agent
    folder whose ATIF is absent or *unreadable*, and its log beside an *unsure* ATIF."""
    # Review (pre-push, 2026-11-02), edge: a listed trajectory.json the platform will
    # not serve counts its run as finished; only a protected slice refuses one: none is.
    listed = set(paths)
    present = listed.difference(unreadable)
    log = f"agent/{agent_log_name(agent_name)}"
    is_team = team or agent_name == TEAM_HARNESS
    kinds: dict[str, str] = {}
    for path in listed:
        kind = record_kind(path, trial_name, agent_name, team=is_team)
        inner = locate(path, trial_name)[1]
        atif = path.removesuffix(inner) + ATIF
        if is_team and inner.startswith("agent/") and inner.count("/") >= 2:
            atif = (
                path.removesuffix(inner)
                + "/".join(inner.split("/")[:2])
                + "/trajectory.json"
            )
        failed = inner == log or FAILED_RUN_LOGS.fullmatch(inner) is not None
        if kind is None and (
            (failed and atif not in present) or (inner == log and atif in unsure)
        ):
            kind = "log"
        if kind is not None:
            kinds[path] = kind
    return kinds


def walks(directory: str, trial_name: str) -> bool:
    """Whether a run directory can hold a recorded file."""
    return _WALKED.fullmatch(locate(directory, trial_name)[1]) is not None


def storable(value: Any) -> Any:
    """*value* with what Postgres refuses replaced in place: NUL, which no text or JSONB
    holds, an unpaired surrogate, which is not UTF-8, and NaN, which is not JSON."""
    if isinstance(value, str):
        return value.replace("\x00", "�").encode("utf-8", "replace").decode()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [storable(item) for item in value]
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    return value


def recorded_paths(
    resolved: ResolvedTrialArtifacts, unreadable: Collection[str] = ()
) -> list[tuple[TrialFileRead, str]]:
    """The run folder's files that record as rows, with their kind, previewable ones
    only: anything else is binary. Blocking."""
    name = resolved.trial_dir.name
    found: list[TrialFileRead] = []
    # An agent folder with no readable ATIF is walked whole, for its CLI's nested logs;
    # for a stored tree, one manifest read backs every directory the walk lists.
    failed: list[str] = []
    listing_of = run_file_pages(resolved)
    pending = [""]
    is_team = resolved.team_members_enabled or resolved.agent_name == TEAM_HARNESS
    while pending:
        directory = pending.pop()
        listing = listing_of(directory)
        found += listing.files
        atif = directory.removesuffix("agent") + ATIF
        # Review (PR 1428), shown invalid: a stored tree, all production keeps, lists a
        # directory whole from one manifest read, so no cap hides its ATIF; the largest
        # failed walk (268 directories) took 0.31 s. A dev host's local tree caps each
        # directory's files, visits and depth in `_run_directory`.
        if locate(directory, name)[1] == "agent" and (
            is_team
            or atif
            not in {row.path for row in listing.files if row.path not in unreadable}
        ):
            failed.append(f"{directory}/")
        pending += [
            path
            for path in listing.directories
            if walks(path, name) or path.startswith(tuple(failed))
        ]
    kinds = recorded(
        (row.path for row in found), name, resolved.agent_name, unreadable, team=is_team
    )
    return [
        (row, kinds[row.path]) for row in found if row.previewable and row.path in kinds
    ]


def _step_columns(
    position: int, step: dict[str, Any], details: dict[str, Any]
) -> dict[str, Any]:
    """A step's row: the outline Task QA reads, then the step itself."""
    columns = storable(outline_row(position, step, trajectory_harness(details)))
    columns["position"] = columns.pop("index")
    if type(columns["step_id"]) is not int:
        columns["step_id"] = None
    if not isinstance(columns["source"], str):
        columns["source"] = None
    return {**columns, "body": storable(step)}


def file_rows(
    resolved: ResolvedTrialArtifacts, row: TrialFileRead, kind: str, record_id: UUID
) -> Generator[_Row, None, None]:
    """A file's rows, ending with its own, read from what its readers are served: a
    trajectory step by step, anything else as chunks. Blocking."""
    download = open_run_file_download(resolved, row.path)
    if download is None:
        return
    name = resolved.trial_dir.name
    digest = hashlib.sha256()
    size = 0
    key = {"record_id": record_id, "path": row.path}

    def served() -> Iterator[str]:
        """The file's scrubbed text, counted and hashed as it passes."""
        nonlocal size
        for chunk in download.chunks:
            if not isinstance(chunk, str):
                raise ValueError("not a text file")
            data = chunk.encode()
            digest.update(data)
            size += len(data)
            yield chunk

    position = 0
    details: dict[str, Any] = {}
    try:
        if kind == "trajectory":
            for member, value in trajectory_parts(served()):
                if member == "step":
                    yield TrialStep, {**key, **_step_columns(position, value, details)}
                    position += 1
                elif member == "agent" and position:
                    # An outline needs the agent, which Harbor writes first: stay a file
                    raise ValueError("agent follows the steps")
                elif member in TRAJECTORY_DETAILS:
                    details[member] = storable(value)
        else:
            pending = ""
            for chunk in served():
                pending += chunk
                while len(pending) >= TEXT_CHUNK_CHARS:
                    text = storable(pending[:TEXT_CHUNK_CHARS])
                    pending = pending[TEXT_CHUNK_CHARS:]
                    yield TrialRecordText, {**key, "position": position, "text": text}
                    position += 1
            if pending:
                text = storable(pending)
                yield TrialRecordText, {**key, "position": position, "text": text}
    finally:
        getattr(download.chunks, "close", lambda: None)()
    yield (
        TrialRecordFile,
        {
            **key,
            "kind": kind,
            "phase": locate(row.path, name)[0],
            "media_type": row.media_type,
            "size_bytes": size,
            "digest": f"sha256:{digest.hexdigest()}",
            "step_count": position if kind == "trajectory" else None,
            "details": details if kind == "trajectory" else None,
        },
    )


def next_batch(rows: Iterator[_Row]) -> list[_Row]:
    """The next rows, up to about `BATCH_CHARS`. Blocking."""
    batch: list[_Row] = []
    size = 0
    for row in rows:
        batch.append(row)
        size += row[1].get("size_chars", 0) + len(row[1].get("text", ""))
        if size >= BATCH_CHARS:
            break
    return batch


async def write_batch(
    session: AsyncSession, trial_id: UUID, record_id: UUID, batch: list[_Row]
) -> bool:
    """Insert one batch holding the job and its record, so neither a purge nor a newer
    copy lands between the check and the rows; False once either has."""
    held = await finished_trial(session, trial_id, lock=True) and await session.scalar(
        sa.select(TrialRecord.record_id)
        .where(TrialRecord.record_id == record_id)
        .with_for_update(read=True, key_share=True)
    )
    if not held:
        await session.rollback()
        return False
    for table in (TrialStep, TrialRecordText, TrialRecordFile):
        values = [row for kind, row in batch if kind is table]
        if values:
            await session.execute(sa.insert(table), values)
    await session.commit()
    await session.close()
    return True


async def _copy_file(
    session: AsyncSession,
    trial_id: UUID,
    record_id: UUID,
    resolved: ResolvedTrialArtifacts,
    row: TrialFileRead,
    kind: str,
) -> int | None:
    """Write one file's rows; 1 when it recorded, 0 when it will not parse, which keeps
    no rows so readers use the file, and None once the run or this copy is gone."""
    recorded = 0
    with closing(file_rows(resolved, row, kind, record_id)) as rows:
        while True:
            try:
                batch = await run_in_projection_slot(lambda: next_batch(rows))
            except (ValueError, RecursionError) as error:
                logger.warning(
                    "trial %s %s not recorded: %s", trial_id, row.path, error
                )
                for table in (TrialStep, TrialRecordText):
                    await session.execute(
                        sa.delete(table).where(
                            table.record_id == record_id, table.path == row.path
                        )
                    )
                await session.commit()
                await session.close()
                return 0
            if not batch:
                return recorded
            if not await write_batch(session, trial_id, record_id, batch):
                return None
            if any(table is TrialRecordFile for table, _ in batch):
                recorded = 1


async def _drop(session: AsyncSession, record_id: UUID) -> None:
    """Remove a copy that will not become current."""
    await session.execute(
        sa.delete(TrialRecord).where(TrialRecord.record_id == record_id)
    )
    await session.commit()


async def _seal(
    session: AsyncSession, trial_id: UUID, record_id: UUID, revision: str, files: int
) -> dict[str, Any] | None:
    """Make the finished copy the one readers use, unless the run moved under it."""
    current = await finished_trial(session, trial_id, lock=True)
    if current is None:
        await _drop(session, record_id)
        return None
    if source_revision(*current) != revision:
        await _drop(session, record_id)
        return {"state": "pending"}
    # One lock order for every sealer: the second waits, then finds itself gone.
    held = await session.scalars(
        sa.select(TrialRecord.record_id)
        .where(TrialRecord.trial_id == trial_id)
        .order_by(TrialRecord.record_id)
        .with_for_update()
    )
    if record_id not in held.all():
        await session.rollback()
        return {"state": "pending"}
    await session.execute(
        sa.delete(TrialRecord).where(
            TrialRecord.trial_id == trial_id, TrialRecord.record_id != record_id
        )
    )
    await session.execute(
        sa.update(TrialRecord)
        .where(TrialRecord.record_id == record_id)
        .values(complete=True)
    )
    await session.commit()
    return {"state": "available", "files": files}


async def save_trial_records(
    session: AsyncSession,
    trial_id: UUID,
    *,
    secrets: SecretStore,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
) -> dict[str, Any] | None:
    """Copy trial files in batches, masked as the file routes serve them, current once
    whole; the record committed first marks the retry. None if trial or copy is gone."""
    loaded = await finished_trial(session, trial_id)
    if loaded is None:
        return None
    revision = source_revision(*loaded)
    if await _record_at(session, loaded[0], revision) is not None:
        return {"state": "current"}
    is_team = await trial_is_team(session, loaded[0])
    await session.execute(
        sa.delete(TrialRecord).where(
            TrialRecord.trial_id == trial_id, TrialRecord.complete.is_(False)
        )
    )
    record_id = uuid4()
    session.add(
        TrialRecord(
            record_id=record_id,
            trial_id=trial_id,
            source_revision=revision,
            extractor_version=_extractor_version(
                loaded[0].agent_name, has_team_members=is_team
            ),
            scrub_version=file_scrub.SCRUB_VERSION,
        )
    )
    await session.commit()
    loaded = await finished_trial(session, trial_id)
    if loaded is None:
        await _drop(session, record_id)
        return None
    scrubber = await build_run_scrubber(session, secrets, loaded[0].job_id)
    if scrubber is None:
        return {"state": "unavailable"}
    resolved = await locate_trial_artifacts(
        session,
        loaded[0],
        storage=storage,
        original_storage=original_storage,
        lane_output_storage=lane_output_storage,
    )
    await session.close()
    if resolved is None:
        return {"state": "unavailable"}
    # Review (2026-11-15), shown invalid: copies made before exact masking do not stay
    # current. This change raised `SCRUB_VERSION` from 1 to 2, and `_record_at` matches
    # on it, so an older complete copy is rebuilt.
    resolved = replace(resolved, scrubber=scrubber, team_members_enabled=is_team)
    files = 0
    unreadable: set[str] = set()

    async def copy(rows: list[tuple[TrialFileRead, str]]) -> bool:
        """Copy *rows*, noting each trajectory no copy can parse; False once gone."""
        nonlocal files
        for row, kind in rows:
            copied = await _copy_file(session, trial_id, record_id, resolved, row, kind)
            if copied is None:
                return False
            files += copied
            if kind == "trajectory" and not copied:
                unreadable.add(row.path)
        return True

    try:
        found = await run_in_projection_slot(lambda: recorded_paths(resolved))
        whole = await copy(found)
        if whole and unreadable:
            # A trajectory no copy can read leaves its folder's CLI log the transcript.
            done = {row.path for row, _ in found}
            again = await run_in_projection_slot(
                lambda: recorded_paths(resolved, unreadable)
            )
            whole = await copy([(r, k) for r, k in again if r.path not in done])
        if not whole:
            await _drop(session, record_id)
            return None
    finally:
        await resolved.aclose()
    return await _seal(session, trial_id, record_id, revision, files)


async def _record_at(session: AsyncSession, trial: Trial, revision: str) -> UUID | None:
    """The trial's complete record for *revision* from this copy and scrub version."""
    return await session.scalar(
        sa.select(TrialRecord.record_id).where(
            TrialRecord.trial_id == trial.trial_id,
            TrialRecord.complete,
            TrialRecord.source_revision == revision,
            TrialRecord.extractor_version
            == _extractor_version_sql(trial.trial_id, trial.agent_name),
            TrialRecord.scrub_version == file_scrub.SCRUB_VERSION,
        )
    )


async def record_paths(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> set[str] | None:
    """The run paths the trial's current record holds as rows, or None without one."""
    loaded = await authorized_trial(session, principal, trial_id)
    if loaded is None:
        return None
    record_id = await _record_at(session, loaded[0], source_revision(*loaded))
    if record_id is None:
        return None
    rows = await session.scalars(
        sa.select(TrialRecordFile.path).where(TrialRecordFile.record_id == record_id)
    )
    return set(rows)


async def recorded_file(
    session: AsyncSession, principal: Principal, trial_id: UUID, path: str
) -> TrialRecordFile | None:
    """One file's row, for a viewer who can read the trial's files; None sends the
    reader to the file, as for a trial with no record or one a regrade moved past."""
    loaded = await authorized_trial(session, principal, trial_id)
    if loaded is None:
        return None
    record_id = await _record_at(session, loaded[0], source_revision(*loaded))
    if record_id is None:
        return None
    # A copy replaced between this read and its rows costs one failed or empty tool
    # call, and the next call resolves the new copy; no lock holds a seal or a purge
    # up for a read, which would trade that for waits on every Task QA file read.
    return await session.get(TrialRecordFile, (record_id, path))


async def recorded_steps(
    session: AsyncSession, file: TrialRecordFile, offset: int, limit: int
) -> list[TrialStep]:
    """A page of a recorded trajectory's steps, in file order."""
    rows = await session.scalars(
        sa.select(TrialStep)
        .where(TrialStep.record_id == file.record_id, TrialStep.path == file.path)
        .order_by(TrialStep.position)
        .offset(offset)
        .limit(limit)
    )
    return list(rows)


async def recorded_outline(
    session: AsyncSession, file: TrialRecordFile, offset: int, limit: int
) -> list[dict[str, Any]]:
    """A page of `step_outline` rows, read without touching any step's body."""
    rows = await session.execute(
        sa.select(
            TrialStep.position.label("index"),
            TrialStep.step_id,
            TrialStep.source,
            TrialStep.tool_names,
            TrialStep.prompt_tokens,
            TrialStep.completion_tokens,
            TrialStep.cached_tokens,
            TrialStep.size_chars,
            TrialStep.tool_errors,
        )
        .where(TrialStep.record_id == file.record_id, TrialStep.path == file.path)
        .order_by(TrialStep.position)
        .offset(offset)
        .limit(limit)
    )
    return [dict(row) for row in rows.mappings()]


async def _first_match(
    session: AsyncSession, file: TrialRecordFile, query: str, offset: int
) -> int | None:
    """Where *query* first sits at or past *offset*, casefolded as `text_window` finds
    it, read a chunk at a time and keeping enough of the last to span the two."""
    # Review note (PR 1363): casefolding can shift a position, and the window's lead of
    # SEARCH_LEAD_CHARS keeps the hit in view; `QaTools.text_window` drifts more.
    needle = query.casefold()
    first = offset // TEXT_CHUNK_CHARS
    rows = await session.stream(
        sa.select(TrialRecordText.position, TrialRecordText.text)
        .where(
            TrialRecordText.record_id == file.record_id,
            TrialRecordText.path == file.path,
            TrialRecordText.position >= first,
        )
        .order_by(TrialRecordText.position)
        .execution_options(yield_per=BATCH_CHARS // TEXT_CHUNK_CHARS)
    )
    tail = ""
    try:
        async for position, text in rows:
            skipped = offset % TEXT_CHUNK_CHARS if position == first else 0
            joined = tail + text[skipped:].casefold()
            found = joined.find(needle)
            if found >= 0:
                return position * TEXT_CHUNK_CHARS + skipped + found - len(tail)
            tail = joined[max(0, len(joined) - len(needle) + 1) :]
    finally:
        await rows.close()
    return None


async def recorded_window(
    session: AsyncSession, file: TrialRecordFile, args: dict[str, Any]
) -> dict[str, Any]:
    """A window of a log or grading file, as `text_window` reads one, from only the
    chunks it overlaps, which include the character that says whether more follows."""
    offset = max(0, int(args.get("offset", 0)))
    query = args.get("search")
    if query:
        found = await _first_match(session, file, str(query), offset)
        if found is None:
            return {"matches": [], "content": ""}
        offset = max(0, found - SEARCH_LEAD_CHARS)
    chunks = await session.scalars(
        sa.select(TrialRecordText.text)
        .where(
            TrialRecordText.record_id == file.record_id,
            TrialRecordText.path == file.path,
            TrialRecordText.position.between(
                offset // TEXT_CHUNK_CHARS,
                (offset + TEXT_WINDOW_CHARS) // TEXT_CHUNK_CHARS,
            ),
        )
        .order_by(TrialRecordText.position)
    )
    read = "".join(chunks)
    start = offset % TEXT_CHUNK_CHARS
    end = start + TEXT_WINDOW_CHARS
    return {
        "content": read[start:end],
        "offset": offset,
        "next_offset": offset + TEXT_WINDOW_CHARS if end < len(read) else None,
    }


async def saved_group_tasks(
    session: AsyncSession, group_ids: Sequence[UUID]
) -> list[UUID]:
    """The tasks saved groups name, which choose a backfill's trials."""
    definitions = await session.scalars(
        sa.select(LeaderboardGroup.definition).where(
            LeaderboardGroup.group_id.in_(group_ids)
        )
    )
    return [UUID(task) for item in definitions for task in item.get("task_ids", [])]


async def trials_missing_records(
    session: AsyncSession,
    *,
    task_ids: Sequence[UUID] | None = None,
    limit: int | None = None,
    stored_only: bool = False,
) -> list[UUID]:
    """Finished harbor-run trials with no current complete record, newest first, of
    *task_ids* when given; with `stored_only`, only trials some copy has started."""
    return await stale_trial_ids(
        session,
        TrialRecord,
        {"scrub_version": file_scrub.SCRUB_VERSION},
        current=sa.and_(
            TrialRecord.complete,
            TrialRecord.extractor_version
            == _extractor_version_sql(Trial.trial_id, Trial.agent_name),
        ),
        task_ids=task_ids,
        limit=limit,
        stored_only=stored_only,
    )


async def refresh_stale_records(
    sessions: async_sessionmaker[AsyncSession],
    *,
    secrets: SecretStore,
    storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    original_storage: ObjectStorage | None = None,
) -> Counter[str]:
    """The worker's start-up pass: finish what a copy left unfinished and re-copy what
    a regrade or a new version moved past; an uncopied trial waits for the backfill."""

    async def stale(session: AsyncSession) -> list[UUID]:
        """The records this pass finishes or redoes."""
        return await trials_missing_records(session, stored_only=True)

    return await refresh_stale(
        sessions,
        label="trial records",
        find=stale,
        saver=partial(save_trial_records, secrets=secrets),
        storage=storage,
        lane_output_storage=lane_output_storage,
        original_storage=original_storage,
        concurrency=COPY_CONCURRENCY,
    )
