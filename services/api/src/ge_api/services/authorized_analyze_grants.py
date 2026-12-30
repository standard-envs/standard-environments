"""Authorized Analyze board grants and non-grant outcomes (ADR-0125, pass five)."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeBoardGrant,
    AnalyzeBoardState,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CustomBenchmark,
    User,
)
from ge_api.services import analyze_stats
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_core.ports.identity import Principal, Role

#: Deterministic audience priorities in `analyze_board_grants` / `analyze_board_states`.
GRANT_PRIORITY_OWNER = 1
GRANT_PRIORITY_ADMIN = 2


async def is_default_group(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    group: AnalyzeGroupStats,
    defaults: dict[tuple[UUID, UUID], UUID | None],
) -> bool:
    """Whether *group* is the benchmark group's default partition."""
    pair = (group.benchmark_id, group.group_id)
    if pair not in defaults:
        try:
            chosen, _ = await analyze_stats.benchmark_partition(
                session, benchmark, group.group_id, None
            )
            defaults[pair] = chosen.board_id
        except analyze_stats.AnalyzeStatsUnavailable:
            defaults[pair] = None
    chosen_id = defaults[pair]
    return (
        chosen_id == group.board_id if chosen_id is not None else bool(group.is_default)
    )


async def evaluate_resolved_board(
    session: AsyncSession,
    viewer: Principal,
    benchmark: CustomBenchmark,
    row: AnalyzeGroupStats | AnalyzeModelStats,
    resolved: analyze_stats.ResolvedBenchmarkBoard,
) -> tuple[analyze_stats.Checked | None, bool]:
    """Run viewer-specific authorization and hidden-task checks on a resolved board."""
    # A pending request may select a different marked partition; never grant it here.
    if resolved.stored.board_id != row.board_id:
        return None, resolved.pending
    try:
        checked = await analyze_stats._authorize_benchmark_board(
            session, viewer, benchmark, resolved
        )
    except analyze_stats.AnalyzeStatsUnavailable:
        return None, False
    # Review finding (r4961984141, no-trial task_ids unchecked) shown invalid:
    # `*checked` passes `compared` to `_status`, `_document`/`q.TASKS` carry
    # covered-trial tasks only, and REST `_served` / `zero_readable_boards` match.
    main, judge, _, _ = checked
    trials = {*main.trial_ids, *(judge.trial_ids if judge else ())}
    hidden, _ = await analyze_stats._hidden_tasks(
        session, viewer, trials, benchmark.benchmark_id
    )
    if hidden:
        return None, False
    return checked, False


async def evaluate_audience_board(
    session: AsyncSession,
    viewer: Principal,
    benchmark: CustomBenchmark,
    row: AnalyzeGroupStats | AnalyzeModelStats,
    group: AnalyzeGroupStats | None,
    setup: UUID | None,
) -> tuple[analyze_stats.Checked | None, bool]:
    """Check one audience's board eligibility; returns `(checked, False)` or
    `(None, waiting)` on unavailability, partition mismatch, or hidden tasks."""
    try:
        resolved = await analyze_stats._resolve_benchmark_board(
            session,
            benchmark,
            group.group_id if group else None,
            group.partition_id if group else None,
            setup,
        )
    except analyze_stats.AnalyzeStatsUnavailable:
        return None, False
    return await evaluate_resolved_board(session, viewer, benchmark, row, resolved)


def _grant_state_row(
    row: AnalyzeGroupStats | AnalyzeModelStats,
    benchmark_id: UUID,
    *,
    key: str,
    priority: int,
    is_default: bool,
    waiting: bool,
) -> AnalyzeBoardState:
    """Build one non-grant outcome row for an authorized custom benchmark audience."""
    group = row if isinstance(row, AnalyzeGroupStats) else None
    setup = row.settings_id if isinstance(row, AnalyzeModelStats) else None
    return AnalyzeBoardState(
        board_id=row.board_id,
        key=key,
        priority=priority,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=setup,
        group_id=group.group_id if group else None,
        partition_id=group.partition_id if group else None,
        is_default=is_default,
        waiting=waiting,
    )


async def authorized_answers(
    session: AsyncSession,
    board_ids: Collection[UUID],
) -> tuple[list[AnalyzeBoardGrant], list[AnalyzeBoardState]]:
    """Compute owner (`user:<owner>`) and admin (`audience:evidence`) grants for custom
    boards outside `public_analyze_boards`, sharing selection and intrinsic reads."""
    # Review finding (PR #5142, cross-board batch SQL across board_ids) declined per
    # Evidence rule 4: no slow drain measured; runs outside lock (1034, 1) (cf. #3005).
    targets = list(board_ids)
    if not targets:
        return [], []
    admin_viewer = Principal(user_id=f"stand-in:{uuid4()}", role=Role.ADMIN)
    grants: list[AnalyzeBoardGrant] = []
    states: list[AnalyzeBoardState] = []
    defaults: dict[tuple[UUID, UUID], UUID | None] = {}
    for table in (AnalyzeGroupStats, AnalyzeModelStats):
        query = (
            sa.select(table, CustomBenchmark, User)
            .join(CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id)
            .outerjoin(User, User.user_id == CustomBenchmark.owner_id)
            .where(
                table.board_id == sa.any_(uuid_array(targets)),
                CustomBenchmark.deletion_started_at.is_(None),
            )
        )
        for row, benchmark, owner in await session.execute(query):
            group = row if isinstance(row, AnalyzeGroupStats) else None
            setup = row.settings_id if isinstance(row, AnalyzeModelStats) else None
            default = (
                await is_default_group(session, benchmark, group, defaults)
                if group
                else False
            )
            audiences: list[tuple[int, str, Principal]] = []
            if owner is not None and owner.is_active:
                audiences.append(
                    (
                        GRANT_PRIORITY_OWNER,
                        f"user:{owner.user_id}",
                        Principal(user_id=owner.user_id, role=owner.role),
                    )
                )
            audiences.append((GRANT_PRIORITY_ADMIN, EVIDENCE_KEY, admin_viewer))
            try:
                resolved = await analyze_stats._resolve_benchmark_board(
                    session,
                    benchmark,
                    group.group_id if group else None,
                    group.partition_id if group else None,
                    setup,
                )
            except analyze_stats.AnalyzeStatsUnavailable:
                for priority, key, _ in audiences:
                    states.append(
                        _grant_state_row(
                            row,
                            benchmark.benchmark_id,
                            key=key,
                            priority=priority,
                            is_default=default,
                            waiting=False,
                        )
                    )
                continue
            intrinsics: dict[
                tuple[UUID, UUID | None, bool], analyze_stats.IntrinsicStatus
            ] = {}
            for priority, key, viewer in audiences:
                checked, waiting = await evaluate_resolved_board(
                    session, viewer, benchmark, row, resolved
                )
                if checked is None:
                    states.append(
                        _grant_state_row(
                            row,
                            benchmark.benchmark_id,
                            key=key,
                            priority=priority,
                            is_default=default,
                            waiting=waiting,
                        )
                    )
                    continue
                main, judge, compared, pending = checked
                pair_key = (
                    main.board_id,
                    judge.board_id if judge else None,
                    pending,
                )
                intrinsic = intrinsics.get(pair_key)
                if intrinsic is None:
                    intrinsic = await analyze_stats._intrinsic_status(
                        session, main, judge, compared, pending
                    )
                    intrinsics[pair_key] = intrinsic
                grants.append(
                    AnalyzeBoardGrant(
                        board_id=main.board_id,
                        key=key,
                        priority=priority,
                        owner_kind="benchmark",
                        owner_id=benchmark.benchmark_id,
                        settings_id=setup,
                        group_id=group.group_id if group else None,
                        partition_id=group.partition_id if group else None,
                        is_default=default,
                        computed_at=main.computed_at,
                        judge_board_id=judge.board_id if judge else None,
                        judge_computed_at=judge.computed_at if judge else None,
                        status=await analyze_stats._status_with_intrinsic(
                            session, viewer, main, judge, intrinsic
                        ),
                    )
                )
    return grants, states


async def _replace_pairs(
    session: AsyncSession, table: Any, rows: list[dict[str, Any]]
) -> None:
    """Write only changed authorized grant or state rows, keyed by `(board_id, key)`."""
    if not rows:
        return
    put = insert(table.__table__)
    changed = {
        name: put.excluded[name] for name in rows[0] if name not in {"board_id", "key"}
    }
    await session.execute(
        put.on_conflict_do_update(
            index_elements=[table.board_id, table.key],
            set_=changed,
            where=sa.or_(
                *(getattr(table, k).is_distinct_from(v) for k, v in changed.items())
            ),
        ),
        rows,
    )


async def clamp_grant_waits(
    writer: AsyncSession,
    wanted_grant_states: dict[tuple[UUID, str], dict[str, Any]],
) -> set[tuple[UUID, str]]:
    """Keep `waiting=True` only for `(board_id, key)` pairs holding a grant or wait."""
    grant_waits: set[tuple[UUID, str]] = {
        wait_pair for wait_pair, row in wanted_grant_states.items() if row["waiting"]
    }
    if not grant_waits:
        return set()
    wait_boards = uuid_array(b for b, _ in grant_waits)
    wait_keys = text_array(k for _, k in grant_waits)
    standing = sa.union_all(
        sa.select(AnalyzeBoardGrant.board_id, AnalyzeBoardGrant.key).where(
            in_arrays(
                (AnalyzeBoardGrant.board_id, AnalyzeBoardGrant.key),
                wait_boards,
                wait_keys,
            )
        ),
        sa.select(AnalyzeBoardState.board_id, AnalyzeBoardState.key).where(
            in_arrays(
                (AnalyzeBoardState.board_id, AnalyzeBoardState.key),
                wait_boards,
                wait_keys,
            ),
            AnalyzeBoardState.waiting,
        ),
    )
    grant_waits &= {(b, k) for b, k in await writer.execute(standing)}
    for wait_pair, row in wanted_grant_states.items():
        row["waiting"] = wait_pair in grant_waits
    return grant_waits


async def persist_authorized_grants(
    writer: AsyncSession,
    grant_done: Collection[UUID],
    wanted_grants: dict[tuple[UUID, str], dict[str, Any]],
    wanted_grant_states: dict[tuple[UUID, str], dict[str, Any]],
) -> set[UUID]:
    """Reconcile `analyze_board_grants` and `analyze_board_states` under pass-5 lock,
    returning the boards that already held a kept grant."""
    if not grant_done:
        return set()
    done_ids = uuid_array(grant_done)
    existing_grants = {
        (b, k)
        for b, k in await writer.execute(
            sa.select(AnalyzeBoardGrant.board_id, AnalyzeBoardGrant.key).where(
                AnalyzeBoardGrant.board_id == sa.any_(done_ids)
            )
        )
    }
    kept_grant_boards = {b for b, _ in existing_grants & wanted_grants.keys()}
    if gone_grants := sorted(existing_grants - wanted_grants.keys()):
        await writer.execute(
            sa.delete(AnalyzeBoardGrant).where(
                in_arrays(
                    (AnalyzeBoardGrant.board_id, AnalyzeBoardGrant.key),
                    uuid_array(b for b, _ in gone_grants),
                    text_array(k for _, k in gone_grants),
                )
            )
        )
    await _replace_pairs(writer, AnalyzeBoardGrant, list(wanted_grants.values()))
    existing_states = {
        (b, k)
        for b, k in await writer.execute(
            sa.select(AnalyzeBoardState.board_id, AnalyzeBoardState.key).where(
                AnalyzeBoardState.board_id == sa.any_(done_ids)
            )
        )
    }
    if gone_states := sorted(existing_states - wanted_grant_states.keys()):
        await writer.execute(
            sa.delete(AnalyzeBoardState).where(
                in_arrays(
                    (AnalyzeBoardState.board_id, AnalyzeBoardState.key),
                    uuid_array(b for b, _ in gone_states),
                    text_array(k for _, k in gone_states),
                )
            )
        )
    await _replace_pairs(writer, AnalyzeBoardState, list(wanted_grant_states.values()))
    return kept_grant_boards


#: Startup backfill SQL so asks survive a migrate-before-deploy rollout cleanly.
_SEED_MISSING_ASKS = """
INSERT INTO public_analyze_asks (board_id)
SELECT m.board_id FROM (
    SELECT board_id, benchmark_id FROM analyze_group_stats
    UNION ALL SELECT board_id, benchmark_id FROM analyze_model_stats
) m
JOIN custom_benchmarks b USING (benchmark_id)
WHERE b.deletion_started_at IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM public_analyze_boards p WHERE p.board_id = m.board_id
  )
  AND NOT EXISTS (
      SELECT 1 FROM analyze_board_grants g WHERE g.board_id = m.board_id
  )
  AND NOT EXISTS (
      SELECT 1 FROM analyze_board_states s WHERE s.board_id = m.board_id
  )
ON CONFLICT DO NOTHING
"""


async def seed_missing_authorized_asks(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Queue live custom boards lacking both public grants and authorized outcomes."""
    async with factory.begin() as session:
        await session.execute(sa.text(_SEED_MISSING_ASKS))
