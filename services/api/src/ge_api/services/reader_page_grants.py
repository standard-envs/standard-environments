"""Grant a stored leaderboard page to a benchmark's ordinary direct sharees."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeModelStats,
    AnalyzeReaderGroupStats,
    AnalyzeReaderModelStats,
    AnalyzeReaderPageAsk,
    AnalyzeReaderPageGrant,
    AnalyzeReaderPageInput,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardTotalsAudience,
    Task,
    TaskShare,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.analyze_parts import Part
from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
from ge_api.services.leaderboard_evidence_parts import store_evidence
from ge_api.services.lock_order import lock_owners
from ge_api.services.ordinary_reader import extra_run_terms, extra_task_version
from ge_api.services.organization_access import own_organizations, shared_organization
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES
from ge_api.services.task_access import public_benchmark
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import ADMIN_ROLES

type ReaderTable = type[AnalyzeReaderGroupStats] | type[AnalyzeReaderModelStats]
_TABLES: tuple[ReaderTable, ...] = (AnalyzeReaderGroupStats, AnalyzeReaderModelStats)
_Ask, _Grant, _Watch = (
    AnalyzeReaderPageAsk,
    AnalyzeReaderPageGrant,
    AnalyzeReaderPageInput,
)

_MEMBERSHIPS = " UNION ".join(
    f"SELECT job_id FROM {table.__tablename__} JOIN groups USING(group_id)"
    for table in MEMBERSHIP_TABLES
)
_INPUTS = f"""
WITH groups AS (
    SELECT group_id, organization_id, submitted_by, custom_benchmark_id
    FROM run_groups
    WHERE custom_benchmark_id = :benchmark OR group_id = ANY(:runs)
),
roots AS ({_MEMBERSHIPS}),
covered_trials AS (
    SELECT unnest(:trials) trial_id
    UNION SELECT trial_id FROM trial_outcomes
    WHERE root_agent_job_id IN (SELECT job_id FROM roots)
),
jobs AS (
    SELECT job_id FROM roots
    UNION SELECT job_id FROM trials JOIN covered_trials USING(trial_id)
    UNION SELECT root_agent_job_id
    FROM trial_outcomes JOIN covered_trials USING(trial_id)
),
families AS (
    SELECT DISTINCT org, name FROM tasks WHERE task_id = ANY(:tasks)
),
versions AS (
    SELECT t.task_id, t.organization_id, t.contributor_id
    FROM tasks t JOIN families USING(org, name)
),
accounts AS (
    SELECT owner_id AS user_id FROM custom_benchmarks WHERE benchmark_id = :benchmark
    UNION SELECT user_id FROM custom_benchmark_shares WHERE benchmark_id = :benchmark
    UNION SELECT contributor_id FROM versions
    UNION SELECT user_id FROM task_shares JOIN versions USING(task_id)
    UNION SELECT submitted_by FROM groups
    UNION SELECT submitted_by FROM job_submissions JOIN jobs USING(job_id)
    UNION SELECT submitted_by FROM trials JOIN covered_trials USING(trial_id)
),
ids(id) AS (
    SELECT CAST(:benchmark AS uuid)
    UNION SELECT organization_id FROM custom_benchmarks WHERE benchmark_id = :benchmark
    UNION SELECT md5('reader_page/' || CAST(:benchmark AS text))::uuid
    UNION SELECT group_id FROM groups
    UNION SELECT group_id FROM unnest(:runs) group_id
    UNION SELECT md5('reader_group/' || group_id::text)::uuid FROM groups
    UNION SELECT custom_benchmark_id FROM groups
    UNION SELECT organization_id FROM groups
    UNION SELECT job_id FROM jobs
    UNION SELECT md5('reader_root/' || job_id::text)::uuid FROM jobs
    UNION SELECT organization_id FROM job_submissions JOIN jobs USING(job_id)
    UNION SELECT trial_id FROM covered_trials
    UNION SELECT task_id FROM run_group_tasks JOIN groups USING(group_id)
    UNION SELECT task_id FROM job_submissions JOIN jobs USING(job_id)
    UNION SELECT task_id FROM trials JOIN covered_trials USING(trial_id)
    UNION SELECT task_id FROM versions
    UNION SELECT organization_id FROM versions
    UNION SELECT parent_task_id
    FROM task_run_returns JOIN versions ON fork_task_id = task_id
    UNION SELECT benchmark_id FROM custom_benchmark_tasks JOIN versions USING(task_id)
    UNION SELECT md5('reader_family/' || jsonb_build_array(org, name)::text)::uuid
    FROM families
    UNION SELECT md5('reader_task/' || task_id::text)::uuid FROM versions
    UNION SELECT md5('reader_user/' || user_id)::uuid FROM accounts
    UNION SELECT md5('user/' || user_id)::uuid FROM accounts
)
SELECT id FROM ids WHERE id IS NOT NULL
"""


class Page(NamedTuple):
    """A reader page's current identity, selection and evidence coverage."""

    board_id: UUID
    page_id: UUID
    benchmark_id: UUID
    settings_id: UUID | None
    group_id: UUID | None
    partition_id: str | None
    is_default: bool
    group_position: int | None
    computed_at: datetime
    task_ids: list[UUID]
    trials: list[UUID]
    runs: list[UUID]


def _pages(
    *, benchmark: UUID | None = None, boards: Collection[UUID] | None = None
) -> Any:
    """Find nonempty stored page versions and their private coverage."""
    arms = []
    for table in _TABLES:
        standard = table is AnalyzeReaderGroupStats
        stmt = sa.select(
            table.board_id,
            table.page_id,
            table.benchmark_id,
            (sa.null() if standard else AnalyzeReaderModelStats.settings_id).label(
                "settings_id"
            ),
            (AnalyzeReaderGroupStats.group_id if standard else sa.null()).label(
                "group_id"
            ),
            (AnalyzeReaderGroupStats.partition_id if standard else sa.null()).label(
                "partition_id"
            ),
            (AnalyzeReaderGroupStats.is_default if standard else sa.true()).label(
                "is_default"
            ),
            (AnalyzeReaderGroupStats.group_position if standard else sa.null()).label(
                "group_position"
            ),
            table.computed_at,
            table.task_ids,
            table.page_trial_ids.label("trials"),
            (table.named_run_group_ids + table.run_group_ids).label("runs"),
        ).join(CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id)
        stmt = stmt.where(
            table.page_id.is_not(None),
            table.page.is_not(None),
            CustomBenchmark.deletion_started_at.is_(None),
        )
        if benchmark is not None:
            stmt = stmt.where(table.benchmark_id == benchmark)
        if boards is not None:
            stmt = stmt.where(table.board_id == sa.any_(uuid_array(boards)))
        arms.append(stmt)
    return sa.union_all(*arms).subquery("reader_pages")


def _covered(page: Page) -> sa.Select[Any]:
    """Match the whole group on Standard and the single saved row on Model."""
    table: Any = (
        AnalyzeReaderModelStats
        if page.settings_id is not None
        else AnalyzeReaderGroupStats
    )
    selection = (
        table.settings_id == page.settings_id
        if page.settings_id is not None
        else table.group_id == page.group_id
    )
    return sa.select(sa.func.unnest(table.task_ids)).where(
        table.benchmark_id == page.benchmark_id, selection
    )


def _admission(page: Page) -> sa.Select[Any]:
    """Return freshness for an eligible page and no row for an ineligible one."""
    from ge_api.services.reader_changes import reader_fresh

    benchmark = CustomBenchmark
    owner = (
        sa.select(benchmark.owner_id)
        .where(benchmark.benchmark_id == page.benchmark_id)
        .scalar_subquery()
    )
    share, user = CustomBenchmarkShare, User
    live_share = (
        sa.select(1)
        .join(user, user.user_id == share.user_id)
        .where(
            share.benchmark_id == page.benchmark_id,
            share.user_id != owner,
            user.is_active,
            user.role.not_in(ADMIN_ROLES),
            ~sa.func.coalesce(
                benchmark.organization_id.in_(own_organizations(user.user_id)), False
            ),
        )
        .correlate(benchmark)
        .select_from(share)
        .exists()
    )

    def non_owner(column: Any) -> sa.ColumnElement[bool]:
        """Block evidence attributed to someone other than the benchmark owner."""
        return column.is_distinct_from(owner)

    hidden_version = extra_task_version(
        page.benchmark_id,
        _covered(page),
        sa.or_(
            Task.contributor_id.is_distinct_from(owner),
            Task.visibility == TaskVisibility.PUBLIC_FORK,
            shared_organization(Task.organization_id),
            sa.exists().where(TaskShare.task_id == Task.task_id),
            sa.exists().where(
                CustomBenchmarkTask.task_id == Task.task_id,
                CustomBenchmarkTask.benchmark_id != page.benchmark_id,
            ),
        ),
    )
    manifest = LeaderboardTotalsAudience
    table: Any = (
        AnalyzeReaderModelStats
        if page.settings_id is not None
        else AnalyzeReaderGroupStats
    )
    fresh = sa.and_(
        table.reader_generation == manifest.generation,
        table.base_generation == manifest.base_generation,
        reader_fresh(page.benchmark_id),
    )
    if page.settings_id is not None:
        fresh = sa.and_(fresh, table.owner_computed_at == AnalyzeModelStats.computed_at)
    statement = (
        sa.select(sa.func.coalesce(fresh, False))
        .select_from(benchmark)
        .join(manifest, manifest.benchmark_id == benchmark.benchmark_id)
        .join(table, table.benchmark_id == benchmark.benchmark_id)
        .where(
            benchmark.benchmark_id == page.benchmark_id,
            benchmark.archived_at.is_(None),
            benchmark.deletion_started_at.is_(None),
            ~public_benchmark(),
            live_share,
            ~sa.or_(*extra_run_terms(page.benchmark_id, non_owner), hidden_version),
            table.board_id == page.board_id,
            table.page_id == page.page_id,
            table.computed_at == page.computed_at,
            manifest.audience == ORDINARY_AUDIENCE,
        )
    )
    if page.settings_id is not None:
        statement = statement.outerjoin(
            AnalyzeModelStats, AnalyzeModelStats.settings_id == table.settings_id
        )
    return statement


async def _inputs(session: AsyncSession, page: Page) -> set[UUID]:
    """Watch all benchmark runs and the union of a Standard group's task families."""
    covered = await session.scalars(_covered(page))
    statement = sa.text(_INPUTS).bindparams(
        sa.bindparam("benchmark", page.benchmark_id, type_=sa.Uuid),
        sa.bindparam("tasks", list(covered), type_=sa.ARRAY(sa.Uuid)),
        sa.bindparam("trials", page.trials, type_=sa.ARRAY(sa.Uuid)),
        sa.bindparam("runs", page.runs, type_=sa.ARRAY(sa.Uuid)),
    )
    direct = {
        value
        for value in (page.board_id, page.settings_id, page.group_id)
        if value is not None
    }
    return direct | set(await session.scalars(statement))


async def lock_analyze_grants(session: AsyncSession) -> None:
    """Serialize Analyze grants and reader debt with pass-five withdrawal."""
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(1034, 1)))


async def _register(
    session: AsyncSession, board: UUID, needed: set[UUID], held: set[UUID]
) -> None:
    """Add newly discovered watches before any eligibility can be acted on."""
    if added := needed - held:
        await session.execute(
            insert(_Watch).on_conflict_do_nothing(),
            [{"source_id": source, "board_id": board} for source in sorted(added)],
        )


async def _held(session: AsyncSession, board: UUID) -> set[UUID]:
    """Return the watches registered for the board in this snapshot."""
    return set(
        await session.scalars(
            sa.select(_Watch.source_id).where(_Watch.board_id == board)
        )
    )


async def _settle(
    session: AsyncSession,
    board: UUID,
    page: Page | None,
    needed: set[UUID],
    held: set[UUID],
    generation: int | None,
    fresh: bool | None,
) -> None:
    """Replace the grant, prune finished watches and acknowledge its exact ask."""
    if page is None or fresh is None:
        await session.execute(sa.delete(_Grant).where(_Grant.board_id == board))
    elif not fresh:
        # Keep an authorized version through score debt; do not grant a stale version.
        await session.execute(
            sa.delete(_Grant).where(
                _Grant.board_id == board, _Grant.page_id != page.page_id
            )
        )
        await session.execute(
            sa.update(_Grant)
            .where(
                _Grant.board_id == board,
                _Grant.page_id == page.page_id,
                ~_Grant.updating,
            )
            .values(updating=True)
        )
    else:
        values = {
            column.name: getattr(page, column.name)
            for column in _Grant.__table__.columns
            if column.name not in ("key", "updating")
        }
        values.update(key=f"bench:{page.benchmark_id}", updating=False)
        upsert = insert(_Grant).values(**values)
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=[_Grant.board_id, _Grant.key],
                set_={
                    name: upsert.excluded[name]
                    for name in values
                    if name not in ("board_id", "key")
                },
            )
        )
    if obsolete := held - needed:
        await session.execute(
            sa.delete(_Watch).where(
                _Watch.board_id == board,
                _Watch.source_id == sa.any_(uuid_array(obsolete)),
            )
        )
    if generation is not None:
        await session.execute(
            sa.delete(_Ask).where(_Ask.board_id == board, _Ask.generation == generation)
        )


async def store_reader_page_grants(
    session: AsyncSession, benchmark: UUID, table: ReaderTable
) -> None:
    """Register and publish the writer's pages after its source rows have flushed."""
    await session.flush()
    await lock_analyze_grants(session)
    saved = _pages(benchmark=benchmark)
    for page in (Page(*row) for row in await session.execute(sa.select(saved))):
        if (page.settings_id is not None) != (table is AnalyzeReaderModelStats):
            continue
        held = await _held(session, page.board_id)
        needed = await _inputs(session, page)
        await _register(session, page.board_id, needed, held)
        generation = await session.scalar(
            sa.select(_Ask.generation).where(_Ask.board_id == page.board_id)
        )
        fresh = await session.scalar(_admission(page))
        await _settle(session, page.board_id, page, needed, held, generation, fresh)


async def seed_reader_page_asks(factory: async_sessionmaker[AsyncSession]) -> None:
    """Recover missing grants at startup without moving an outstanding request."""
    pages = _pages()
    missing = sa.select(pages.c.board_id).where(
        ~sa.exists().where(_Grant.board_id == pages.c.board_id)
    )
    async with factory.begin() as session:
        await lock_analyze_grants(session)
        await session.execute(
            insert(_Ask).from_select(["board_id"], missing).on_conflict_do_nothing()
        )


async def _mirror(session: AsyncSession, page: Page) -> None:
    """Copy inline evidence on already stored versions into their board parts."""
    table = (
        AnalyzeReaderModelStats
        if page.settings_id is not None
        else AnalyzeReaderGroupStats
    )
    inline: Mapping[str, Any] | None = await session.scalar(
        sa.select(table.evidence_parts).where(
            table.board_id == page.board_id,
            table.page_id == page.page_id,
            table.computed_at == page.computed_at,
        )
    )
    if inline:
        await store_evidence(
            session,
            page.board_id,
            [Part(part, item["content"]) for part, item in inline.items()],
        )


class Answer(NamedTuple):
    """The generation read and its page, watches and admission decision."""

    generation: int
    page: Page | None
    held: set[UUID]
    needed: set[UUID]
    fresh: bool | None


async def _answers(session: AsyncSession) -> dict[UUID, Answer]:
    """Decide eligibility when all of a page's watches have been registered."""
    asks = dict(
        (await session.execute(sa.select(_Ask.board_id, _Ask.generation)))
        .tuples()
        .all()
    )
    if not asks:
        return {}
    selected = _pages(boards=asks.keys())
    pages = {
        row.board_id: Page(*row) for row in await session.execute(sa.select(selected))
    }
    answers = {}
    for board, generation in asks.items():
        page = pages.get(board)
        held = await _held(session, board)
        needed = await _inputs(session, page) if page else set()
        fresh = (
            await session.scalar(_admission(page)) if page and needed <= held else None
        )
        answers[board] = Answer(generation, page, held, needed, fresh)
    return answers


async def _publish(
    session: AsyncSession, answers: dict[UUID, Answer], benchmark: UUID | None
) -> None:
    """Keep legacy evidence ahead of the pass-five lock and fence newer asks."""
    if benchmark is not None:
        await lock_owners(session, [benchmark])
    async with session.begin_nested() as evidence:
        for answer in answers.values():
            if answer.fresh and answer.page:
                await _mirror(session, answer.page)
        await lock_analyze_grants(session)
        current = dict(
            (
                await session.execute(
                    sa.select(_Ask.board_id, _Ask.generation).where(
                        _Ask.board_id == sa.any_(uuid_array(answers))
                    )
                )
            )
            .tuples()
            .all()
        )
        if any(
            current.get(board) != answer.generation for board, answer in answers.items()
        ):
            await evidence.rollback()
            return

    for board, answer in answers.items():
        generation, page, held, needed, fresh = answer
        if needed - held:
            await _register(session, board, needed, held)
            await session.execute(
                sa.update(_Ask)
                .where(_Ask.board_id == board, _Ask.generation == generation)
                .values(generation=sa.text("DEFAULT"))
            )
            continue
        # Debt routing shares the lock but keeps the generation and the old grant.
        if page is not None and fresh:
            fresh = await session.scalar(_admission(page))
        await _settle(session, board, page, needed, held, generation, fresh)


async def drain_reader_page_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Answer registered requests and let new registrations wake another snapshot."""
    async with factory.begin() as read:
        await read.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        answers = await _answers(read)
    by_benchmark: dict[UUID | None, dict[UUID, Answer]] = defaultdict(dict)
    for board, answer in answers.items():
        by_benchmark[answer.page.benchmark_id if answer.page else None][board] = answer
    for benchmark, batch in by_benchmark.items():
        async with factory.begin() as writer:
            await _publish(writer, batch, benchmark)
    return bool(answers), False
