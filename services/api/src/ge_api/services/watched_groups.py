"""Watched groups: a saved group's new trials analyzed when its runs finish, with no one
opening the board; okf/architectures/analyze-board.md, "Watched groups"."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Iterable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import ANALYZE_PLUGIN
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobSubmission,
    LeaderboardGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    WatchedGroup,
)
from ge_api.services.analyses import target_spec
from ge_api.services.analyze_new_trials import new_trials
from ge_api.services.analyze_stats import BOARD_OWNERS, BoardOwner
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_api.services.plugin_runs import (
    PluginRunRefused,
    launch_plugin_run,
    parties_active,
)
from ge_api.services.run_group_retries import owner_principal
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A job that will write nothing more.
_FINISHED = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def _job_finished() -> sa.ColumnElement[bool]:
    """A job at its end, by either column the run group's own state reads; coalesced
    because `terminal_status` is NULL until then, and a negated NULL matches nothing."""
    return sa.func.coalesce(JobSubmission.terminal_status, JobSubmission.status).in_(
        _FINISHED
    )


async def _runs_running(session: AsyncSession, runs: Collection[UUID]) -> bool:
    """Whether any of these run groups' current jobs is still going: a retry's
    replacement counts and the job it replaced does not, as the group's state has it."""
    if not runs:
        return False
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    RunGroupAttemptSlot.group_id == sa.any_(uuid_array(runs)),
                    RunGroupAttemptCurrentExecution.slot_id
                    == RunGroupAttemptSlot.slot_id,
                    JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                    ~_job_finished(),
                )
            )
        )
    )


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


async def finished_watched_owners(
    session: AsyncSession, owners: Iterable[tuple[str, UUID]], jobs: Collection[UUID]
) -> list[tuple[str, UUID]]:
    """The *owners* with a watched group, once a run these *jobs* belong to has no job
    left going, so a long run asks for its rebuild once and not once per job."""
    marked = set(owners)
    watched = marked & await _watched_owners(session) if marked else set()
    if not watched:
        return []
    finished = (
        await session.execute(
            sa.select(JobSubmission.job_id, RunGroupAttemptExecution.group_id)
            .outerjoin(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .where(JobSubmission.job_id == sa.any_(uuid_array(jobs)), _job_finished())
        )
    ).all()
    if not finished:
        return []
    runs = sorted({run for _, run in finished if run is not None})
    # Two last jobs committing together must not each read the other as still running.
    for run in runs:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"watched-run:{run}"},
        )
    return [] if await _runs_running(session, runs) else sorted(watched)


async def _covered(
    session: AsyncSession, kind: BoardOwner, owner_id: UUID, group_id: UUID
) -> tuple[list[UUID], set[UUID]]:
    """The trials and run groups a saved group's stored boards cover, one per partition;
    the kind's first table, since the judge pairing is the owner's and not a group's."""
    table = kind.tables[0]
    trials: set[UUID] = set()
    runs: set[UUID] = set()
    rows = await session.execute(
        sa.select(table.trial_ids, table.run_group_ids).where(
            getattr(table, kind.owner_column) == owner_id,
            table.group_id == group_id,
        )
    )
    for board_trials, board_runs in rows:
        trials.update(board_trials)
        runs.update(board_runs)
    return sorted(trials), runs


async def _launch_group(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    kind: BoardOwner,
    owner_id: UUID,
    row_id: UUID,
) -> None:
    """Start the analysis of one watched group's new trials as its watcher, unless a
    run is still going, no trial is theirs to send or the set already launched."""
    watch = await session.get(WatchedGroup, row_id, with_for_update=True)
    group = await session.get(LeaderboardGroup, row_id)
    # A route's sign-in refuses an inactive account; a launch from a worker has none.
    if (
        watch is None
        or group is None
        or not await parties_active(session, watch.watched_by)
    ):
        return
    covered, runs = await _covered(session, kind, owner_id, group.group_id)
    if await _runs_running(session, runs):
        return
    principal: Principal = await owner_principal(session, watch.watched_by)
    fresh = await new_trials(session, principal, covered)
    trials = fresh["launch_trial_ids"]
    joined = ",".join(map(str, trials))
    digest = f"sha256:{hashlib.sha256(joined.encode()).hexdigest()}"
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
    """Check each of an owner's watched groups in its own commit, at the end of a
    rebuild pass; a refusal is logged with no digest, so the next event retries."""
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
    digest, so a second click starts nothing again."""
    row = await session.get(WatchedGroup, group.id, with_for_update=True)
    if watched and row is None:
        session.add(WatchedGroup(group_row_id=group.id, watched_by=user_id))
    if not watched and row is not None:
        await session.delete(row)
    await session.flush()
    return watched


async def is_watched(session: AsyncSession, group: LeaderboardGroup) -> bool:
    """Whether *group* is watched."""
    return await session.get(WatchedGroup, group.id) is not None
