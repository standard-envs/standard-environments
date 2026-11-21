"""Watched groups: a saved group's new trials analyzed when its runs finish, with no one
opening the board; okf/architectures/analyze-board.md, "Watched groups"."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Iterable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_session, async_sessionmaker
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from ge_api.analysis_targets import ANALYZE_PLUGIN, PluginLaunch
from ge_api.db.base import uuid_array
from ge_api.db.session import SETTLED_KEY
from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    LeaderboardGroup,
    PluginSettings,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    Trial,
    WatchedGroup,
)
from ge_api.services.analyses import target_spec
from ge_api.services.analyze_new_trials import new_trials
from ge_api.services.analyze_parts import SCORE, marks_of
from ge_api.services.analyze_rebuild import request_rebuilds
from ge_api.services.analyze_stats import (
    BOARD_OWNERS,
    BoardOwner,
    Family,
    family_owners,
    lock_family_owners,
    mark_family_boards,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_owned,
    refresh_listings,
    require_live,
)
from ge_api.services.dataset_groups import (
    DatasetGroupForbidden,
    watchable_dataset_group,
)
from ge_api.services.lock_order import lock_runs
from ge_api.services.plugin_runs import (
    PluginRunRefused,
    launch_plugin_run,
    load,
    parties_active,
    plugin_launch,
)
from ge_api.services.run_group_retries import owner_principal
from ge_api.services.run_group_settlement import parked_batch_trial, unsettled
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A job that will write nothing more.
_FINISHED = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def _job_finished() -> sa.ColumnElement[bool]:
    """A job with nothing more to write: `terminal_status` lands first, while results
    still ingest, and the score queue fires when `status` flips after them."""
    return JobSubmission.status.in_(_FINISHED)


async def _watched_owners(session: AsyncSession) -> set[tuple[str, UUID]]:
    """The (kind, owner) of every watched group: few rows, read in a writing commit."""
    rows = await session.scalars(
        sa.select(LeaderboardGroup).join(
            WatchedGroup, WatchedGroup.group_row_id == LeaderboardGroup.id
        )
    )
    return {
        (kind.kind, getattr(row, kind.saved_column))
        for row in rows
        for kind in BOARD_OWNERS
        if getattr(row, kind.saved_column) is not None
    }


async def _finished(
    session: AsyncSession, jobs: Collection[UUID]
) -> list[tuple[UUID, UUID | None]]:
    """Each of these *jobs* that finished or waits in a paused run, with its run."""
    rows = (
        await session.execute(
            sa.select(JobSubmission.job_id, RunGroupAttemptExecution.group_id)
            .outerjoin(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .outerjoin(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
            .where(
                JobSubmission.job_id == sa.any_(uuid_array(jobs)),
                sa.or_(
                    _job_finished(),
                    # Review (a never-launched job reads as stopped too) stands: any
                    # job queued in a paused run waits on the pause, however it was
                    # queued, so it stops there as a finished one does; a retry queued
                    # into a run with nothing launched asks one more pass, by design.
                    sa.and_(
                        RunGroup.paused_at.is_not(None),
                        sa.or_(
                            JobSubmission.status == RunStatus.PENDING,
                            parked_batch_trial(),
                        ),
                    ),
                ),
            )
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


async def _closed_runs(
    session: AsyncSession, jobs: Collection[UUID], *, take_turns: bool
) -> set[UUID | None]:
    """The runs of these *jobs* that stopped running with nothing left going, and None
    for a finished job in no run; *take_turns* makes two last jobs read each other."""
    finished = await _finished(session, jobs)
    runs = sorted({run for _, run in finished if run is not None})
    # Two last jobs committing together must not each read the other as still running.
    if take_turns:
        await lock_runs(session, runs)
    # A paused run stays open only while a job it launched is unsettled (`_unsettled`).
    open_runs = {run for run in runs if await unsettled(session, [run], paused=False)}
    return {run for _, run in finished} - open_runs


async def runs_ended(
    session: AsyncSession, jobs: Collection[UUID]
) -> tuple[set[UUID], bool]:
    """The runs of these *jobs* with nothing going, and whether every job is in a run
    still going; taken in turns, so two last jobs committing together see it end."""
    # Review (this lock queues a run's job ends) does not hold: a job's own commit
    # projects it (`project_pending`), so two last jobs read each other as running and
    # both would mark `score`, leaving the run uncompared. The lock lasts the commit's
    # tail, where the same commits already queue on the board's mark row.
    closed = await _closed_runs(session, jobs, take_turns=True)
    return {run for run in closed if run is not None}, bool(jobs) and not closed


async def run_families(session: AsyncSession, runs: Collection[UUID]) -> set[Family]:
    """The task families of these *runs*: every board holding one compares its run
    groups again when the run ends."""
    if not runs:
        return set()
    families = await session.execute(
        sa.select(Task.org, Task.name)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.task_id == Task.task_id,
        )
        .where(RunGroupAttemptExecution.group_id.in_(sorted(runs)))
        .distinct()
    )
    return set(families.tuples())


async def run_jobs(session: AsyncSession, runs: Collection[UUID]) -> set[UUID]:
    """Every job these *runs* executed, whose trials decide which boards their end may
    mark; the last job of a run often holds no trial."""
    if not runs:
        return set()
    return set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.job_id)
            .where(RunGroupAttemptExecution.group_id.in_(sorted(runs)))
            .distinct()
        )
    )


async def finished_watched_owners(
    session: AsyncSession,
    families: Iterable[Family],
    jobs: Collection[UUID],
    ended: bool | None = None,
) -> list[tuple[str, UUID]]:
    """The owners of *families* with a watched group, once a run of these *jobs* has
    nothing going (*ended*, read here when the caller has not); every job asks."""
    # Review (PR 1381), kept: the watch rows come first because they are the cheap gate.
    # They are only what someone switched on, and the family filter suggested instead
    # takes queries per owner kind on every drain, watched or not.
    watched = await _watched_owners(session)
    if not watched or not jobs:
        return []
    # One run with nothing left is enough, and a job in no run waits on nothing.
    if ended is None:
        ended = bool(await _closed_runs(session, jobs, take_turns=True))
    if not ended:
        return []
    # Review (PR 1381, #1830), kept: another owner's run on a shared task wakes this
    # owner's pass too, but that pass sets no mark and launches only from trials the
    # boards store and the watcher reads, so for a run they cannot count it changes
    # nothing a reader sees; a counted run launches without waiting for a reader.
    return sorted(watched & await family_owners(session, families))


async def settled_runs(session: AsyncSession, jobs: Collection[UUID]) -> set[UUID]:
    """The runs of these *jobs* that finished or wait in a paused run."""
    finished = await _finished(session, jobs) if jobs else []
    return {run for _, run in finished if run is not None}


async def plan_settled(
    session: AsyncSession, jobs: Collection[UUID], paused: Collection[UUID] = ()
) -> None:
    """Take the turns and owner locks that asking for these *jobs* and releasing these
    *paused* runs will need, in stage order, so their marks lock nothing new."""
    runs = await settled_runs(session, jobs)
    await lock_runs(session, runs)
    await lock_family_owners(session, await run_families(session, runs | set(paused)))


async def ask_after_retry_decisions(
    session: AsyncSession, jobs: Collection[UUID]
) -> None:
    """Ask as a job's end does once these *jobs* have their retry decisions: one that
    leaves no replacement changes no status, so no later event would ask."""
    await plan_settled(session, jobs)
    families = await session.execute(
        sa.select(Task.org, Task.name)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.task_id == Task.task_id,
        )
        .where(RunGroupAttemptExecution.job_id == sa.any_(uuid_array(jobs)))
    )
    # A run that ends on a retry decision has no last job to mark its boards.
    closed, going = await runs_ended(session, jobs)
    asked = await finished_watched_owners(
        session, set(families.tuples()), jobs, bool(jobs) and not going
    )
    if ended := await run_families(session, closed):
        marked = await mark_family_boards(
            session, ended, jobs=await run_jobs(session, closed)
        )
        asked = sorted({*asked, *marked})
    if asked:
        request_rebuilds(session, asked, run_finished=True)


async def release_paused(session: AsyncSession, runs: Collection[UUID]) -> None:
    """Ask at once for the boards and setups these paused *runs* may count that a score
    mark holds, and ask each listing of their benchmarks to refresh after its gap."""
    await plan_settled(session, (), runs)
    families = await run_families(session, runs)
    jobs = await run_jobs(session, runs)
    if held := await mark_family_boards(session, families, jobs=jobs, held_only=True):
        request_rebuilds(session, held, run_finished=True)
    # A listing holds its parts in its refresh, with no mark to read, so a pause asks
    # it alone, as a rename does; `_ask_listings` asks it with a held board's pass.
    owners = await family_owners(session, families)
    benchmarks = [owner for kind, owner in owners if kind == "benchmark"]
    await refresh_listings(session, CustomBenchmark.benchmark_id.in_(benchmarks))


async def ask_settled_now(session: AsyncSession) -> None:
    """Ask for the jobs `ask_at_commit` recorded, now: a path that locks a campaign
    calls it first."""
    jobs = session.info.pop(SETTLED_KEY, None)
    if jobs:
        # The commit's own flush comes after the listener: the cancel's stamps first.
        await session.flush()
        await ask_after_retry_decisions(session, jobs)


def ask_settled_on_commit(sync_session: Session) -> None:
    """`before_commit` listener: ask for what `ask_settled_now` finds recorded; a
    savepoint release is skipped."""
    session = async_session(sync_session)
    if session is not None and not sync_session.in_nested_transaction():
        await_only(ask_settled_now(session))


async def _covered(
    session: AsyncSession, kind: BoardOwner, owner_id: UUID, group_id: UUID
) -> tuple[list[UUID], set[UUID], list[UUID]]:
    """A saved group's trials, runs and boards, from the kind's first table (the judge
    pairing is the owner's); a dataset's board stores no runs, so its trials name them.
    """
    table = kind.tables[0]
    trials: set[UUID] = set()
    runs: set[UUID] = set()
    boards: list[UUID] = []
    rows = await session.execute(
        sa.select(table.trial_ids, table.run_group_ids, table.board_id).where(
            getattr(table, kind.owner_column) == owner_id,
            table.group_id == group_id,
        )
    )
    for board_trials, board_runs, board in rows:
        trials.update(board_trials)
        runs.update(board_runs)
        boards.append(board)
    if trials and not runs:
        runs.update(
            await session.scalars(
                sa.select(RunGroupAttemptExecution.group_id)
                .join(Trial, Trial.job_id == RunGroupAttemptExecution.job_id)
                .where(Trial.trial_id == sa.any_(uuid_array(trials)))
                .distinct()
            )
        )
    return sorted(trials), runs, boards


async def _may_watch(
    session: AsyncSession, group: LeaderboardGroup, principal: Principal
) -> bool:
    """What the toggle's route asked, asked again: a share or a role can be revoked
    since, and an archived benchmark takes no new work."""
    try:
        if group.custom_benchmark_id is not None:
            if not (principal.is_admin or principal.role is Role.CONTRIBUTOR):
                return False
            require_live(
                await load_owned(
                    session, principal, group.custom_benchmark_id, edit=True
                )
            )
        elif group.dataset_id is not None:
            await watchable_dataset_group(
                session, group.dataset_id, group.group_id, principal
            )
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict, DatasetGroupForbidden):
        return False
    return True


async def _launch_group(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    kind: BoardOwner,
    owner_id: UUID,
    row_id: UUID,
) -> None:
    """Analyze one watched group's new trials as its watcher, unless they may no longer
    watch, a run is going, none is theirs or the set launched; a marked board raises."""
    group = await session.get(LeaderboardGroup, row_id, with_for_update=True)
    watch = await session.get(WatchedGroup, row_id, with_for_update=True)
    # A route's sign-in refuses an inactive account; a launch from a worker has none.
    if (
        watch is None
        or group is None
        or not await parties_active(session, watch.watched_by)
    ):
        return
    principal: Principal = await owner_principal(session, watch.watched_by)
    if not await _may_watch(session, group, principal):
        return
    covered, runs, boards = await _covered(session, kind, owner_id, group.group_id)
    if await unsettled(session, sorted(runs)):
        return
    marks = await marks_of(session, boards)
    # A score mark is a board held for a run still going, one this board's stored
    # runs may not name yet: its end asks again, so this waits and does not fail.
    if any(why == SCORE for _, why in marks.values()):
        return
    if marks:
        raise RuntimeError("the group's board still holds a mark")
    # TM-30 accepts a planted run reaching the watcher's own credential only when the
    # admin lets everyone launch; otherwise no one else's run files go without a click.
    # Review (PR 1381), kept: a run queued under everyone keeps its trial set if the
    # admin narrows the switch while it waits; `queued_run_refusal` reads it again.
    plugin = await session.get(PluginSettings, ANALYZE_PLUGIN)
    own_only = plugin_launch(load(ANALYZE_PLUGIN), plugin) != PluginLaunch.EVERYONE
    fresh = await new_trials(session, principal, covered, own_only=own_only)
    trials = fresh["launch_trial_ids"]
    joined = ",".join(map(str, trials))
    digest = f"sha256:{hashlib.sha256(joined.encode()).hexdigest()}"
    # Review (PR 1381), kept: only the last set is remembered. Going back to an earlier
    # set takes a failed analysis and then a purge, and those trials are still unread.
    if not trials or digest == watch.launched_digest:
        return
    spec = target_spec(
        round_id=None,
        group_id=None,
        job_ids=fresh["launch_job_ids"],
        max_jobs=None,
        trial_ids=trials,
    )
    await launch_plugin_run(
        session, services, api, spec, principal, ANALYZE_PLUGIN, catalogs=catalogs
    )
    watch.launched_digest = digest


async def launch_watched_groups(
    sessions: async_sessionmaker[AsyncSession],
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    kind_name: str,
    owner_id: UUID,
) -> None:
    """Check each of an owner's watched groups in its own commit after a rebuild pass; a
    refusal waits for the next event; any other failure raises after all are checked."""
    [kind] = [row for row in BOARD_OWNERS if row.kind == kind_name]
    async with sessions() as session:
        watched = list(
            await session.scalars(
                sa.select(WatchedGroup.group_row_id)
                .join(
                    LeaderboardGroup, LeaderboardGroup.id == WatchedGroup.group_row_id
                )
                .where(getattr(LeaderboardGroup, kind.saved_column) == owner_id)
            )
        )
    failed: list[UUID] = []
    for row_id in watched:
        try:
            async with sessions() as session:
                await _launch_group(
                    session, services, api, catalogs, kind, owner_id, row_id
                )
                await session.commit()
        except PluginRunRefused as exc:
            logger.warning(
                "watched group launch refused group=%s code=%s", row_id, exc.code
            )
        except Exception:
            # No digest stored, and the other groups still run.
            logger.exception("watched group launch failed group=%s", row_id)
            failed.append(row_id)
    # This may be the pass a run's end asked for, so Temporal retries it: a launched
    # group's digest skips it, and a mark the rebuild left gets another try.
    if failed:
        raise RuntimeError(f"watched group launches failed: {failed}")


async def benchmark_group(
    session: AsyncSession, benchmark_id: UUID, group_id: UUID
) -> LeaderboardGroup:
    """A benchmark's saved group; its default group has no row, so no watch."""
    row = await session.scalar(
        sa.select(LeaderboardGroup).where(
            LeaderboardGroup.custom_benchmark_id == benchmark_id,
            LeaderboardGroup.group_id == group_id,
        )
    )
    if row is None:
        raise CustomBenchmarkNotFound("no such leaderboard group")
    return row


async def set_watched(
    session: AsyncSession, group: LeaderboardGroup, user_id: str, watched: bool
) -> bool:
    """Turn watching *group* on as *user_id*, or off; already on keeps its watcher and
    digest, so a second click starts nothing again, even two first clicks at once."""
    if watched:
        await session.execute(
            insert(WatchedGroup)
            .values(group_row_id=group.id, watched_by=user_id)
            .on_conflict_do_nothing()
        )
        return watched
    row = await session.get(WatchedGroup, group.id, with_for_update=True)
    if row is not None:
        await session.delete(row)
        await session.flush()
    return watched


async def is_watched(session: AsyncSession, group: LeaderboardGroup) -> bool:
    """Whether *group* is watched."""
    return await session.get(WatchedGroup, group.id) is not None
