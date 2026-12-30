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
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CanonicalDatasetPublication,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardModelSettings,
    Task,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_stats
from ge_api.services.dataset_groups import automatic_group_id
from ge_api.services.organization_access import shared_organization
from ge_api.services.run_visibility import EVIDENCE_KEY, MEMBER_KEY
from ge_api.services.task_access import AudiencePrincipal
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Principal, Role

#: Deterministic audience priorities in `analyze_board_grants` / `analyze_board_states`.
GRANT_PRIORITY_OWNER = 1
GRANT_PRIORITY_ADMIN = 2
GRANT_PRIORITY_SHARE = 3
GRANT_PRIORITY_MEMBER = 4
GRANT_PRIORITY_SIGNED_IN = 5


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
    try:
        checked = await analyze_stats._authorize_benchmark_board(
            session, viewer, benchmark, resolved
        )
    except analyze_stats.AnalyzeStatsUnavailable:
        return None, False
    # Review finding (r4961984141, no-trial task_ids unchecked) shown invalid:
    # `*checked` passes `compared` to `_status`, `_document`/`q.TASKS` carry
    # covered-trial tasks only, and REST `_served` / `zero_readable_boards` match.
    main, judge, _, pending = checked
    # A pending request may select a different marked partition; never grant it here.
    if main.board_id != row.board_id:
        return None, pending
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


def benchmark_sharing() -> tuple[sa.Exists, sa.Exists]:
    """Whether the benchmark has a direct share and belongs to a shared organization."""
    has_share = sa.exists().where(
        CustomBenchmarkShare.benchmark_id == CustomBenchmark.benchmark_id
    )
    shared_org = shared_organization(CustomBenchmark.organization_id)
    return has_share, shared_org


def benchmark_audiences(
    benchmark: CustomBenchmark,
    owner: Principal | None,
    admin_viewer: Principal,
    *,
    shared: bool,
    team: bool,
) -> list[tuple[int, str, Principal]]:
    """Reader candidates for a non-deleting benchmark's Analyze and Run scores pages."""
    audiences: list[tuple[int, str, Principal]] = []
    if owner is not None:
        audiences.append((GRANT_PRIORITY_OWNER, f"user:{owner.user_id}", owner))
    audiences.append((GRANT_PRIORITY_ADMIN, EVIDENCE_KEY, admin_viewer))
    if shared:
        audiences.append(
            (
                GRANT_PRIORITY_SHARE,
                f"bench:{benchmark.benchmark_id}",
                AudiencePrincipal(
                    user_id=f"stand-in:{uuid4()}",
                    role=Role.CONTRIBUTOR,
                    granted_benchmark_id=benchmark.benchmark_id,
                ),
            )
        )
    if team and benchmark.archived_at is None:
        audiences.append(
            (
                GRANT_PRIORITY_MEMBER,
                f"{MEMBER_KEY}{benchmark.organization_id}",
                AudiencePrincipal(
                    user_id=f"stand-in:{uuid4()}",
                    role=Role.CONTRIBUTOR,
                    member_organization_id=benchmark.organization_id,
                ),
            )
        )
    return audiences


async def authorized_answers(
    session: AsyncSession,
    board_ids: Collection[UUID],
) -> tuple[list[AnalyzeBoardGrant], list[AnalyzeBoardState]]:
    """Prove each audience against the same selection and intrinsic reads."""
    # Review finding (PR #5142, cross-board batch SQL across board_ids) declined per
    # Evidence rule 4: no slow drain measured; runs outside lock (1034, 1) (cf. #3005).
    targets = list(board_ids)
    if not targets:
        return [], []
    admin_viewer = Principal(user_id=f"stand-in:{uuid4()}", role=Role.ADMIN)
    grants: list[AnalyzeBoardGrant] = []
    states: list[AnalyzeBoardState] = []
    defaults: dict[tuple[UUID, UUID], UUID | None] = {}
    has_share, shared_org = benchmark_sharing()
    for table in (AnalyzeGroupStats, AnalyzeModelStats):
        query = (
            sa.select(table, CustomBenchmark, User, has_share, shared_org)
            .join(CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id)
            .outerjoin(User, User.user_id == CustomBenchmark.owner_id)
            .where(
                table.board_id == sa.any_(uuid_array(targets)),
                CustomBenchmark.deletion_started_at.is_(None),
            )
        )
        for row, benchmark, owner, shared, team in await session.execute(query):
            group = row if isinstance(row, AnalyzeGroupStats) else None
            setup = row.settings_id if isinstance(row, AnalyzeModelStats) else None
            default = (
                await is_default_group(session, benchmark, group, defaults)
                if group
                else False
            )
            audiences = benchmark_audiences(
                benchmark,
                Principal(user_id=owner.user_id, role=owner.role)
                if owner is not None and owner.is_active
                else None,
                admin_viewer,
                shared=shared,
                team=team,
            )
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
    dataset_grants, dataset_states = await _dataset_authorized_answers(
        session, targets, admin_viewer
    )
    grants.extend(dataset_grants)
    states.extend(dataset_states)
    return grants, states


async def is_default_dataset_group(
    session: AsyncSession,
    group: AnalyzeDatasetStats,
    defaults: dict[tuple[UUID, UUID], UUID | None],
) -> bool:
    """Whether *group* is the dataset group's default partition."""
    pair = (group.dataset_id, group.group_id)
    if pair not in defaults:
        try:
            chosen, _ = await analyze_stats.dataset_partition(
                session, group.dataset_id, group.group_id, None
            )
            defaults[pair] = chosen.board_id
        except analyze_stats.AnalyzeStatsUnavailable:
            defaults[pair] = None
    chosen_id = defaults[pair]
    return (
        chosen_id == group.board_id
        if chosen_id is not None
        else group.partition_id == ""
    )


def _dataset_state_row(
    row: AnalyzeDatasetStats | AnalyzeDatasetModelStats,
    *,
    key: str,
    priority: int,
    is_default: bool,
    waiting: bool,
) -> AnalyzeBoardState:
    """Build one non-grant outcome row for an authorized dataset audience."""
    group = row if isinstance(row, AnalyzeDatasetStats) else None
    setup = row.settings_id if isinstance(row, AnalyzeDatasetModelStats) else None
    return AnalyzeBoardState(
        board_id=row.board_id,
        key=key,
        priority=priority,
        owner_kind="dataset",
        owner_id=row.dataset_id,
        settings_id=setup,
        group_id=group.group_id if group else None,
        partition_id=group.partition_id if group else None,
        is_default=is_default,
        waiting=waiting,
    )


async def _dataset_authorized_answers(
    session: AsyncSession,
    targets: list[UUID],
    admin_viewer: Principal,
) -> tuple[list[AnalyzeBoardGrant], list[AnalyzeBoardState]]:
    """Compute `owner_kind='dataset'` grants and non-grant outcomes for published
    dataset groups and model setups."""
    signed_in_viewer = Principal(user_id=f"stand-in:{uuid4()}", role=Role.CONTRIBUTOR)
    grants: list[AnalyzeBoardGrant] = []
    states: list[AnalyzeBoardState] = []
    defaults: dict[tuple[UUID, UUID], UUID | None] = {}
    group_query = (
        sa.select(AnalyzeDatasetStats, LeaderboardGroup, User)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == AnalyzeDatasetStats.dataset_id,
        )
        .outerjoin(
            LeaderboardGroup,
            sa.and_(
                LeaderboardGroup.dataset_id == AnalyzeDatasetStats.dataset_id,
                LeaderboardGroup.group_id == AnalyzeDatasetStats.group_id,
            ),
        )
        .outerjoin(User, User.user_id == LeaderboardGroup.created_by)
        .where(AnalyzeDatasetStats.board_id == sa.any_(uuid_array(targets)))
    )
    for row, lg, creator in await session.execute(group_query):
        if lg is None and row.group_id != automatic_group_id(row.dataset_id):
            continue
        audiences: list[tuple[int, str, Principal]] = []
        if lg is not None and lg.kind == "custom":
            if creator is not None and creator.is_active:
                audiences.append(
                    (
                        GRANT_PRIORITY_OWNER,
                        f"user:{creator.user_id}",
                        Principal(user_id=creator.user_id, role=creator.role),
                    )
                )
        else:
            audiences.append((GRANT_PRIORITY_ADMIN, EVIDENCE_KEY, admin_viewer))
            audiences.append(
                (GRANT_PRIORITY_SIGNED_IN, SIGNED_IN_KEY, signed_in_viewer)
            )
        if not audiences:
            continue
        default = await is_default_dataset_group(session, row, defaults)
        try:
            rows, pending = await analyze_stats._partition_rows(
                session,
                AnalyzeDatasetStats,
                AnalyzeDatasetStats.dataset_id == row.dataset_id,
                row.group_id,
                row.partition_id,
            )
        except analyze_stats.AnalyzeStatsUnavailable:
            for priority, key, _ in audiences:
                states.append(
                    _dataset_state_row(
                        row,
                        key=key,
                        priority=priority,
                        is_default=default,
                        waiting=False,
                    )
                )
            continue
        stored = rows[0]
        judge = await session.get(AnalyzeDatasetJudgeStats, row.dataset_id)
        intrinsics: dict[
            tuple[UUID, UUID | None, bool], analyze_stats.IntrinsicStatus
        ] = {}
        compared: sa.Select[Any] | None = None
        for priority, key, viewer in audiences:
            readable = await analyze_stats.readable_group(
                session, row.dataset_id, viewer, row.group_id
            )
            if readable is None:
                states.append(
                    _dataset_state_row(
                        row,
                        key=key,
                        priority=priority,
                        is_default=default,
                        waiting=False,
                    )
                )
                continue
            if stored.board_id != row.board_id:
                states.append(
                    _dataset_state_row(
                        row,
                        key=key,
                        priority=priority,
                        is_default=default,
                        waiting=pending,
                    )
                )
                continue
            trials = frozenset(stored.trial_ids)
            judge_for_viewer: AnalyzeDatasetJudgeStats | None = judge
            if judge_for_viewer is None or not await analyze_stats.trial_set_readable(
                session, viewer, trials | frozenset(judge_for_viewer.trial_ids)
            ):
                judge_for_viewer = None
                if not await analyze_stats.trial_set_readable(session, viewer, trials):
                    states.append(
                        _dataset_state_row(
                            row,
                            key=key,
                            priority=priority,
                            is_default=default,
                            waiting=False,
                        )
                    )
                    continue
            covered = {
                *stored.trial_ids,
                *(judge_for_viewer.trial_ids if judge_for_viewer else ()),
            }
            hidden, _ = await analyze_stats._hidden_tasks(
                session, viewer, covered, None
            )
            if hidden:
                states.append(
                    _dataset_state_row(
                        row,
                        key=key,
                        priority=priority,
                        is_default=default,
                        waiting=False,
                    )
                )
                continue
            if compared is None:
                families = sorted(analyze_stats._compared_families(readable))
                compared = analyze_stats._compared_tasks(families)
            pair_key = (
                stored.board_id,
                judge_for_viewer.board_id if judge_for_viewer else None,
                pending,
            )
            intrinsic = intrinsics.get(pair_key)
            if intrinsic is None:
                intrinsic = await analyze_stats._intrinsic_status(
                    session, stored, judge_for_viewer, compared, pending
                )
                intrinsics[pair_key] = intrinsic
            grants.append(
                AnalyzeBoardGrant(
                    board_id=stored.board_id,
                    key=key,
                    priority=priority,
                    owner_kind="dataset",
                    owner_id=row.dataset_id,
                    settings_id=None,
                    group_id=row.group_id,
                    partition_id=row.partition_id,
                    is_default=default,
                    computed_at=stored.computed_at,
                    judge_board_id=(
                        judge_for_viewer.board_id if judge_for_viewer else None
                    ),
                    judge_computed_at=(
                        judge_for_viewer.computed_at if judge_for_viewer else None
                    ),
                    status=await analyze_stats._status_with_intrinsic(
                        session, viewer, stored, judge_for_viewer, intrinsic
                    ),
                )
            )
    setup_query = (
        sa.select(AnalyzeDatasetModelStats, LeaderboardModelSettings, User)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id
            == AnalyzeDatasetModelStats.dataset_id,
        )
        .join(
            LeaderboardModelSettings,
            sa.and_(
                LeaderboardModelSettings.id == AnalyzeDatasetModelStats.settings_id,
                LeaderboardModelSettings.dataset_id
                == AnalyzeDatasetModelStats.dataset_id,
            ),
        )
        .outerjoin(User, User.user_id == LeaderboardModelSettings.created_by)
        .where(AnalyzeDatasetModelStats.board_id == sa.any_(uuid_array(targets)))
    )
    for row, settings, creator in await session.execute(setup_query):
        setup_audiences: list[tuple[int, str, Principal]] = []
        if settings.kind == "custom":
            if creator is not None and creator.is_active:
                setup_audiences.append(
                    (
                        GRANT_PRIORITY_OWNER,
                        f"user:{creator.user_id}",
                        Principal(user_id=creator.user_id, role=creator.role),
                    )
                )
        else:
            setup_audiences.append((GRANT_PRIORITY_ADMIN, EVIDENCE_KEY, admin_viewer))
            setup_audiences.append(
                (GRANT_PRIORITY_SIGNED_IN, SIGNED_IN_KEY, signed_in_viewer)
            )
        if not setup_audiences:
            continue
        setup_compared = sa.select(Task.task_id).where(
            Task.task_id == sa.any_(uuid_array(list(row.task_ids or ())))
        )
        setup_intrinsic: analyze_stats.IntrinsicStatus | None = None
        for priority, key, viewer in setup_audiences:
            readable_trials = await analyze_stats.trial_set_readable(
                session, viewer, frozenset(row.trial_ids)
            )
            readable_tasks = (
                await analyze_stats.viewer_sees_every_task(
                    session, viewer, row.task_ids or []
                )
                if readable_trials
                else False
            )
            hidden_setup = (
                (
                    await analyze_stats._hidden_tasks(
                        session, viewer, row.trial_ids, None
                    )
                )[0]
                if readable_tasks
                else {}
            )
            if not readable_trials or not readable_tasks or hidden_setup:
                states.append(
                    _dataset_state_row(
                        row,
                        key=key,
                        priority=priority,
                        is_default=False,
                        waiting=False,
                    )
                )
                continue
            if setup_intrinsic is None:
                setup_intrinsic = await analyze_stats._intrinsic_status(
                    session, row, None, setup_compared, False
                )
            grants.append(
                AnalyzeBoardGrant(
                    board_id=row.board_id,
                    key=key,
                    priority=priority,
                    owner_kind="dataset",
                    owner_id=row.dataset_id,
                    settings_id=row.settings_id,
                    group_id=None,
                    partition_id=None,
                    is_default=False,
                    computed_at=row.computed_at,
                    judge_board_id=None,
                    judge_computed_at=None,
                    status=await analyze_stats._status_with_intrinsic(
                        session, viewer, row, None, setup_intrinsic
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
_SEED_MISSING_ASKS = f"""
INSERT INTO public_analyze_asks (board_id)
SELECT DISTINCT board_id FROM (
    SELECT m.board_id FROM (
        SELECT board_id, benchmark_id FROM analyze_group_stats
        UNION ALL SELECT board_id, benchmark_id FROM analyze_model_stats
    ) m
    JOIN custom_benchmarks b USING (benchmark_id)
    CROSS JOIN LATERAL (
        SELECT '{EVIDENCE_KEY}' AS key
        UNION ALL SELECT 'bench:' || b.benchmark_id
            WHERE EXISTS (
                SELECT 1 FROM custom_benchmark_shares sh
                WHERE sh.benchmark_id = b.benchmark_id
            )
        UNION ALL SELECT '{MEMBER_KEY}' || b.organization_id
            WHERE b.archived_at IS NULL AND EXISTS (
                SELECT 1 FROM organizations o
                WHERE o.organization_id = b.organization_id AND o.kind = 'shared'
            )
    ) audience
    WHERE b.deletion_started_at IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public_analyze_boards p WHERE p.board_id = m.board_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM analyze_board_grants g WHERE g.board_id = m.board_id
            AND g.key = audience.key
      )
      AND NOT EXISTS (
          SELECT 1 FROM analyze_board_states s WHERE s.board_id = m.board_id
            AND s.key = audience.key
      )
    UNION ALL
    SELECT dm.board_id FROM (
        SELECT board_id, dataset_id FROM analyze_dataset_stats
        UNION ALL SELECT board_id, dataset_id FROM analyze_dataset_model_stats
    ) dm
    JOIN canonical_dataset_publications dp USING (dataset_id)
    WHERE NOT EXISTS (
        SELECT 1 FROM analyze_board_grants g WHERE g.board_id = dm.board_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM analyze_board_states s WHERE s.board_id = dm.board_id
    )
) missing
ON CONFLICT DO NOTHING
"""


async def seed_missing_authorized_asks(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Queue live custom and dataset boards missing an audience outcome."""
    async with factory.begin() as session:
        await session.execute(sa.text(_SEED_MISSING_ASKS))
