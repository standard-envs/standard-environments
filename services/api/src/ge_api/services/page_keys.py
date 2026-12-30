"""Each stored leaderboard page's keys (`analyze_page_keys`): an account reads a page
and its evidence through Zero when `users.permissions` holds one."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    AnalyzePageKey,
    AnalyzePageKeyAsk,
    CustomBenchmark,
    JobSubmission,
    LeaderboardGroup,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupKey,
    Task,
    TaskKey,
    Trial,
    TrialKey,
    User,
)

# Review (move the mark names to a neutral module to end the cycle with
# `analyze_parts`) does not hold: the mark's commit must drop these keys and the rebuild
# must write them, so the two modules call each other wherever the names live, through
# the function-local imports this package uses for that (`mark_boards`, `clear_mark`).
from ge_api.services.analyze_parts import DEFINITION, MARK
from ge_api.services.organization_access import shared_organization
from ge_api.services.run_visibility import (
    EVIDENCE_KEY,
    MEMBER_KEY,
    OPEN_BENCHMARK_KEY,
    audience_keys,
)
from ge_api.services.task_access import public_benchmark
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.visibility import public_history
from ge_core.ports.identity import Principal, Role

#: The keys every holder of a page key is sure to hold: every active account's, an
#: operator's, and those of an account that is not an operator.
_EVERYONE = audience_keys(Principal(user_id="", role=Role.CONTRIBUTOR))
_OPERATORS = audience_keys(Principal(user_id="", role=Role.ADMIN))
_ACCOUNTS = [*_EVERYONE, OPEN_BENCHMARK_KEY]
#: A custom benchmark's page tables, then a dataset's.
_BENCHMARK = (AnalyzeGroupStats, AnalyzeModelStats)
_DATASET = (AnalyzeDatasetStats, AnalyzeDatasetModelStats)
_KEYS, _IDS = ARRAY(sa.Text), ARRAY(sa.Uuid)


def _narrow_sql() -> str:
    """What a `task_keys` delete runs in its writer's commit: a page listing a task that
    lost a key keeps a key only while that task holds it or the signed-in key."""
    # Sound as each key's holders hold it and the signed-in key (pinned by the test
    # `test_each_keys_holders_hold_it_and_the_signed_in_key`); a skipped row is asked.
    pages = "\n        UNION ALL ".join(
        f"SELECT board_id, page_id, task_ids FROM {table.__tablename__}"
        for table in (*_BENCHMARK, *_DATASET)
    )
    return f"""CREATE FUNCTION analyze_page_keys_narrow() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM analyze_page_keys_old_rows) THEN
        RETURN NULL;
    END IF;
    WITH lost AS (
        SELECT DISTINCT t.task_id FROM analyze_page_keys_old_rows o
        JOIN tasks t ON t.task_id = o.task_id),
    want AS MATERIALIZED (
        SELECT w.task_id, w.key
        FROM task_key_rows(ARRAY(SELECT l.task_id FROM lost l)) w),
    page AS (
        {pages}),
    asked AS (
        INSERT INTO {AnalyzePageKeyAsk.__tablename__} (task_id)
        SELECT l.task_id FROM lost l),
    stale AS (
        SELECT k.board_id, k.page_id, k.key FROM analyze_page_keys k
        JOIN page p ON p.board_id = k.board_id AND p.page_id = k.page_id
        WHERE EXISTS (SELECT 1 FROM lost l
            WHERE l.task_id = ANY(p.task_ids) AND NOT EXISTS (
                SELECT 1 FROM want w WHERE w.task_id = l.task_id
                    AND w.key IN ('{SIGNED_IN_KEY}', k.key)))
        FOR UPDATE OF k SKIP LOCKED)
    DELETE FROM analyze_page_keys d USING stale s
        WHERE d.board_id = s.board_id AND d.page_id = s.page_id AND d.key = s.key;
    RETURN NULL;
END;
$$"""


#: The trigger that runs it: `refresh_task_keys` deletes the keys a task stops holding.
#: Each such task gets an ask, for a page or key a write in flight lands after the drop.
_NARROW = """CREATE TRIGGER analyze_page_keys_narrow AFTER DELETE ON task_keys
    REFERENCING OLD TABLE AS analyze_page_keys_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION analyze_page_keys_narrow()"""


def page_key_sql() -> tuple[str, str]:
    """The statements that install the drop a narrowed task makes in its own commit."""
    return _narrow_sql(), _NARROW


def _keyed(
    table: Any, source: Any, runs: bool, key: Any, held: Any, *clauses: Any
) -> sa.Select[Any]:
    """Each stored page of *table* meeting *clauses* with *key* and the keys *held* by
    each of its holders, over the trials, benchmark runs and tasks it covers."""
    every = sa.func.coalesce(table.page_trial_ids, table.trial_ids)
    named = sa.func.array_cat(table.run_group_ids, table.named_run_group_ids)
    return (
        sa.select(
            table.board_id,
            table.page_id,
            sa.func.array_cat(table.trial_ids, every, type_=_IDS).label("trials"),
            sa.type_coerce(named if runs else sa.null(), _IDS).label("runs"),
            (table.benchmark_id if runs else sa.null()).label("benchmark_id"),
            table.task_ids.label("tasks"),
            key.label("key"),
            sa.type_coerce(held, _KEYS).label("held"),
        )
        .select_from(source)
        .where(
            table.page.is_not(None),
            table.page_id.is_not(None),
            table.task_ids.is_not(None),
            table.named_run_group_ids.is_not(None),
            *clauses,
        )
    )


def _owner_sees() -> sa.Exists:
    """Whether the run group in scope holds a key of the account `User` in scope, its
    benchmark's owner."""
    return (
        sa.exists()
        .where(
            RunGroupKey.group_id == RunGroup.group_id,
            RunGroupKey.key == sa.any_(User.permissions),
        )
        .correlate_except(RunGroupKey)
    )


def _benchmark_keys(table: Any, *joined: Any) -> list[sa.Select[Any]]:
    """Offer the owner's key and, for whole pages, the keys of sharees, organization
    members, public readers and operators."""
    benchmark = CustomBenchmark.benchmark_id == table.benchmark_id
    source = sa.join(table, CustomBenchmark, benchmark).join(
        User, User.user_id == CustomBenchmark.owner_id
    )
    for other, on in joined:
        source = source.join(other, on)
    hidden = (
        sa.exists()
        .where(RunGroup.custom_benchmark_id == table.benchmark_id, ~_owner_sees())
        .correlate_except(RunGroup)
    )
    # Private pages follow the owner's view; live published pages use the public scope,
    # so another user's hidden run cannot withhold `bench:open`.
    whole = (
        sa.func.cardinality(User.permissions) > 0,
        sa.or_(public_benchmark(), ~hidden),
    )
    live = CustomBenchmark.deletion_started_at.is_(None)
    shared = sa.literal("bench:") + sa.cast(table.benchmark_id, sa.Text)
    organization = CustomBenchmark.organization_id
    member = sa.literal(MEMBER_KEY) + sa.cast(organization, sa.Text)

    def keyed(key: Any, held: Any, *clauses: Any) -> sa.Select[Any]:
        """The pages of a benchmark not being deleted, with *key*."""
        return _keyed(table, source, True, key, held, live, *clauses)

    return [
        keyed(sa.literal("user:") + User.user_id, User.permissions),
        keyed(shared, sa.func.array_append(text_array(_ACCOUNTS), shared), *whole),
        # Operators can be members too, so bench:open is not guaranteed.
        keyed(
            member,
            sa.func.array_append(text_array(_EVERYONE), member),
            *whole,
            CustomBenchmark.archived_at.is_(None),
            shared_organization(organization),
        ),
        keyed(
            sa.literal(OPEN_BENCHMARK_KEY),
            text_array(_ACCOUNTS),
            *whole,
            public_benchmark(),
        ),
        keyed(sa.literal(EVIDENCE_KEY), text_array(_OPERATORS), *whole),
    ]


def _dataset_keys(table: Any, owner: Any, on: Any) -> list[sa.Select[Any]]:
    """A dataset page's keys: every account's and the operators' when *owner* (its
    group or model setup) is public, else its creator's."""
    source = sa.join(table, owner, on)
    public = owner.kind == "public"
    own = source.join(User, User.user_id == owner.created_by)
    return [
        _keyed(table, source, False, sa.literal(key), text_array(held), public)
        for key, held in ((SIGNED_IN_KEY, _EVERYONE), (EVIDENCE_KEY, _OPERATORS))
    ] + [
        _keyed(
            table,
            own,
            False,
            sa.literal("user:") + User.user_id,
            User.permissions,
            ~public,
        )
    ]


def _candidates() -> sa.Subquery:
    """Every stored page with each key it may carry and what that key's holders hold."""
    settings = LeaderboardModelSettings
    group = sa.and_(
        LeaderboardGroup.dataset_id == AnalyzeDatasetStats.dataset_id,
        LeaderboardGroup.group_id == AnalyzeDatasetStats.group_id,
    )
    return sa.union_all(
        *_benchmark_keys(AnalyzeGroupStats),
        *_benchmark_keys(
            AnalyzeModelStats,
            (
                settings,
                sa.and_(
                    settings.id == AnalyzeModelStats.settings_id,
                    settings.custom_benchmark_id == AnalyzeModelStats.benchmark_id,
                ),
            ),
        ),
        *_dataset_keys(AnalyzeDatasetStats, LeaderboardGroup, group),
        *_dataset_keys(
            AnalyzeDatasetModelStats,
            settings,
            sa.and_(
                settings.id == AnalyzeDatasetModelStats.settings_id,
                settings.dataset_id == AnalyzeDatasetModelStats.dataset_id,
            ),
        ),
    ).subquery("candidate")


def _each(ids: Any, name: str) -> Any:
    """The ids of the array *ids*, one row each in a column `id`."""
    column = sa.column("id", sa.Uuid)
    return sa.func.unnest(ids).table_valued(column).render_derived(name=name)


def _granted(board_ids: Collection[UUID]) -> sa.Select[Any]:
    """The keys the pages of *board_ids* carry: each candidate whose holders are shown
    every trial, run and task the page covers, on a board with no definition mark."""
    page = _candidates()
    held = sa.any_(page.c.held)
    trials = _each(page.c.trials, "trial")
    runs = _each(page.c.runs, "run")
    trial, run = trials.c.id, runs.c.id

    def some(*tables: Any) -> sa.Exists:
        """An EXISTS over *tables* alone, reading everything else from around it."""
        return sa.exists().select_from(*tables).correlate_except(*tables)

    return sa.select(page.c.board_id, page.c.page_id, page.c.key).where(
        page.c.board_id == sa.any_(uuid_array(list(board_ids))),
        ~some(trials).where(
            ~some(TrialKey).where(TrialKey.trial_id == trial, TrialKey.key == held)
        ),
        # A purged run's trial keeps its keys but is shown to operators alone, as
        # `trial_visible_to` answers, so no other key opens a page that covers one.
        sa.or_(
            sa.literal(EVIDENCE_KEY) == held,
            ~some(trials, Trial, JobSubmission).where(
                Trial.trial_id == trial,
                JobSubmission.job_id == Trial.job_id,
                JobSubmission.purged_at.is_not(None),
            ),
        ),
        ~some(runs).where(
            ~some(RunGroupKey, RunGroup).where(
                RunGroupKey.group_id == run,
                RunGroupKey.key == held,
                RunGroup.group_id == run,
                RunGroup.custom_benchmark_id == page.c.benchmark_id,
            )
        ),
        # A task that is gone hides nothing, as `viewer_sees_every_task` answers. Only
        # `bench:open` takes its `public_history`: every close drops that key alone.
        ~some(Task).where(
            Task.task_id == sa.any_(page.c.tasks),
            ~some(TaskKey).where(TaskKey.task_id == Task.task_id, TaskKey.key == held),
            ~sa.and_(
                page.c.key == OPEN_BENCHMARK_KEY, public_history(page.c.benchmark_id)
            ),
        ),
        # A changed definition takes the page from every reader until its rebuild.
        ~some(AnalyzeBoardPart).where(
            AnalyzeBoardPart.board_id == page.c.board_id,
            AnalyzeBoardPart.part == MARK,
            AnalyzeBoardPart.content["why"].astext == DEFINITION,
        ),
    )


async def page_keys(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, UUID, str]]:
    """Each key a stored page of *board_ids* carries, as (board, page, key)."""
    if not board_ids:
        return set()
    return {
        (board_id, page_id, key)
        for board_id, page_id, key in await session.execute(_granted(board_ids))
    }


async def store_page_keys(session: AsyncSession, board_ids: Collection[UUID]) -> None:
    """Make the stored page keys of *board_ids* the calculated ones, writing only the
    rows that differ; the caller holds the board key lock."""
    if not board_ids:
        return
    triple = (AnalyzePageKey.board_id, AnalyzePageKey.page_id, AnalyzePageKey.key)
    named = AnalyzePageKey.board_id == sa.any_(uuid_array(list(board_ids)))
    held = set((await session.execute(sa.select(*triple).where(named))).tuples())
    want = await page_keys(session, board_ids)
    if gone := sorted(held - want):
        dropped = in_arrays(
            triple,
            uuid_array(board_id for board_id, _, _ in gone),
            uuid_array(page_id for _, page_id, _ in gone),
            text_array(key for _, _, key in gone),
        )
        await session.execute(sa.delete(AnalyzePageKey).where(dropped))
    if missing := sorted(want - held):
        await session.execute(
            insert(AnalyzePageKey).on_conflict_do_nothing(),
            [
                {"board_id": board_id, "page_id": page_id, "key": key}
                for board_id, page_id, key in missing
            ],
        )


async def drop_page_keys(
    session: AsyncSession,
    board_ids: Collection[UUID],
    key: str | None = None,
    benchmark_id: UUID | None = None,
) -> None:
    """Drop the page keys of *board_ids*, only *key* when given, without the key lock,
    and store the ask the worker answers under it: *benchmark_id*'s, else a board's."""
    # Review (wait for a held row, or for a key write in flight) does not hold: waiting
    # here would wait under the caller's row locks, which a locked key write may need.
    # The ask's pass takes the key lock once this commit is in, so it reads that write's
    # rows and this caller's change together (`drain_page_key_asks`).
    ask = sa.insert(AnalyzePageKeyAsk)
    # A benchmark is asked by its id: a page a build commits after this statement's
    # read is not among *board_ids*, and the pass lists the boards once it is locked.
    if benchmark_id is not None:
        await session.execute(ask.values(benchmark_id=benchmark_id))
    if not board_ids:
        return
    triple = (AnalyzePageKey.board_id, AnalyzePageKey.page_id, AnalyzePageKey.key)
    named = uuid_array(list(board_ids))
    free = (
        sa.select(*triple)
        .where(
            AnalyzePageKey.board_id == sa.any_(named),
            sa.true() if key is None else AnalyzePageKey.key == key,
        )
        .with_for_update(skip_locked=True)
    )
    await session.execute(sa.delete(AnalyzePageKey).where(sa.tuple_(*triple).in_(free)))
    if benchmark_id is None:
        asked = sa.select(_each(named, "asked").c.id)
        await session.execute(ask.from_select(["board_id"], asked))


async def close_benchmark_pages(
    session: AsyncSession, benchmark_id: UUID, *, organization_id: UUID | None = None
) -> None:
    """Withdraw the organization's key on private archive, otherwise the public key,
    and ask for a recheck even if no page has landed yet."""
    key = f"{MEMBER_KEY}{organization_id}" if organization_id else OPEN_BENCHMARK_KEY
    boards = await session.scalars(benchmark_page_boards([benchmark_id]))
    await drop_page_keys(session, set(boards), key, benchmark_id)


async def close_task_pages(session: AsyncSession, task_ids: Collection[UUID]) -> None:
    """Drop `bench:open` from the pages listing tasks that leave `public_history`, in
    the commit that changes them, and ask by task for a page stored meanwhile."""
    boards = await session.scalars(asked_boards((), (), task_ids))
    await drop_page_keys(session, set(boards), OPEN_BENCHMARK_KEY)
    asks = [{"task_id": task_id} for task_id in task_ids]
    await session.execute(sa.insert(AnalyzePageKeyAsk), asks)


def benchmark_page_boards(benchmark_ids: Collection[UUID]) -> sa.CompoundSelect[Any]:
    """The boards of the stored pages of the custom benchmarks *benchmark_ids*."""
    named = sa.any_(uuid_array(list(benchmark_ids)))
    return sa.union(
        *(
            sa.select(table.board_id).where(table.benchmark_id == named)
            for table in _BENCHMARK
        )
    )


def asked_boards(
    board_ids: Collection[UUID],
    benchmark_ids: Collection[UUID],
    task_ids: Collection[UUID],
) -> sa.CompoundSelect[Any]:
    """The boards a pass of asks keys again: *board_ids*, those of *benchmark_ids*'
    stored pages and those of each stored page listing one of *task_ids*."""
    tasks = uuid_array(list(task_ids))
    return sa.union(
        sa.select(_each(uuid_array(list(board_ids)), "asked").c.id),
        benchmark_page_boards(benchmark_ids),
        *(
            sa.select(table.board_id).where(table.task_ids.overlap(tasks))
            for table in (*_BENCHMARK, *_DATASET)
        ),
    )


def run_benchmarks(
    group_ids: Collection[UUID], moved: Collection[UUID]
) -> sa.Select[Any]:
    """The benchmarks whose pages a group pass must key again: those of the *moved*
    runs, whose keys changed, and of each run of *group_ids* its owner does not see."""
    benchmark = CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id
    passed = RunGroup.group_id == sa.any_(uuid_array(list(group_ids)))
    return (
        sa.select(RunGroup.custom_benchmark_id)
        .join(CustomBenchmark, benchmark)
        .join(User, User.user_id == CustomBenchmark.owner_id)
        .where(
            sa.or_(
                RunGroup.group_id == sa.any_(uuid_array(list(moved))),
                sa.and_(passed, ~_owner_sees()),
            )
        )
        .distinct()
    )
