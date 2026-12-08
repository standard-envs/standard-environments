"""Stored per-benchmark behind-fork flags (`custom_benchmark_behind_forks`), ask
triggers, and worker drain keeping Zero in sync with `fork_updates.has_behind_forks`."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    BehindForkAsk,
    CustomBenchmark,
    CustomBenchmarkBehindForks,
    User,
)
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_api.services.fork_updates import has_behind_forks
from ge_api.services.key_triggers import trigger_sql
from ge_api.services.member_fork_facts import (
    refresh_member_fork_facts,
    replay_member_fork_changes,
    seed_member_fork_facts,
)
from ge_core.ports.identity import Principal, Role

#: The worker wake a new behind-fork ask sends on `ge_live_changes`.
BEHIND_FORK_SUBJECT = "queue:behind-forks"

#: SQL expression resolving an active fork `f`'s followed origin digest.
_FOLLOWED_ORIGIN_DIGEST = (
    "COALESCE((\n"
    "                    SELECT fc.origin_digest FROM fork_catchups fc\n"
    "                    WHERE fc.org = f.org\n"
    "                        AND fc.name = f.name\n"
    "                        AND fc.forked_from_digest = f.forked_from_digest\n"
    "                        AND fc.from_version <= f.version\n"
    "                    ORDER BY fc.from_version DESC LIMIT 1\n"
    "                ), f.forked_from_digest)"
)

#: SQL fragment joining an active fork `f` to its followed origin task `o`.
_FOLLOWED_ORIGIN_JOIN = f"JOIN tasks o ON o.digest = {_FOLLOWED_ORIGIN_DIGEST}"

#: Tables whose writes can change `has_behind_forks` for a benchmark's owner.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        "SELECT r.benchmark_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks ref_m\n"
        "                JOIN tasks t ON t.task_id = ref_m.task_id\n"
        "                    AND t.digest = ref_m.task_digest\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE ref_m.benchmark_id = r.benchmark_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        (
            "benchmark_id",
            "owner_id",
            "visibility",
            "archived_at",
            "deletion_started_at",
        ),
    ),
    (
        "custom_benchmark_tasks",
        "SELECT r.benchmark_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.task_id AND t.digest = r.task_digest\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("benchmark_id", "task_id", "task_digest"),
    ),
    (
        "tasks",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                WHERE f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        f"                    AND {_FOLLOWED_ORIGIN_DIGEST} = r.digest\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = r.org AND o.name = r.name\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM task_run_returns ret\n"
        "                JOIN tasks rf ON rf.task_id = ret.fork_task_id\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE ret.parent_task_id = r.task_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = rf.org AND o.name = rf.name",
        (
            "task_id",
            "digest",
            "org",
            "name",
            "version",
            "contributor_id",
            "visibility",
            "state",
            "generated_origin",
            "forked_from_digest",
            "superseded_by_task_id",
        ),
    ),
    (
        "task_shares",
        "SELECT b.benchmark_id FROM custom_benchmarks b\n"
        "                JOIN custom_benchmark_tasks m\n"
        "                    ON m.benchmark_id = b.benchmark_id\n"
        "                WHERE m.task_id = r.task_id\n"
        "                UNION\n"
        "                SELECT b.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.task_id\n"
        "                    AND b.owner_id = r.user_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("task_id", "user_id"),
    ),
    (
        "custom_benchmark_shares",
        "SELECT b.benchmark_id FROM custom_benchmark_tasks shared_m\n"
        "                JOIN tasks t ON t.task_id = shared_m.task_id\n"
        "                    AND t.digest = shared_m.task_digest\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE shared_m.benchmark_id = r.benchmark_id\n"
        "                    AND b.owner_id = r.user_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("benchmark_id", "user_id", "can_edit"),
    ),
    (
        "task_run_returns",
        "SELECT m.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.fork_task_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("fork_task_id", "parent_task_id"),
    ),
    (
        "fork_catchups",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                WHERE f.org = r.org\n"
        "                    AND f.name = r.name\n"
        "                    AND f.forked_from_digest = r.forked_from_digest\n"
        "                    AND f.superseded_by_task_id IS NULL",
        ("org", "name", "forked_from_digest", "from_version", "origin_digest"),
    ),
    (
        "users",
        "SELECT b.benchmark_id FROM custom_benchmarks b WHERE b.owner_id = r.user_id",
        ("user_id", "role", "is_active"),
    ),
    (
        "organization_members",
        "SELECT b.benchmark_id FROM organizations g\n"
        "                JOIN custom_benchmarks b ON b.owner_id = r.user_id\n"
        "                WHERE g.organization_id = r.organization_id\n"
        "                    AND g.kind = 'shared'",
        ("organization_id", "user_id"),
    ),
)

# Review note (PR 3148): taking pg_advisory_xact_lock here would invert lock order
# with custom_benchmarks deletes (row lock -> advisory lock) when a transaction writes
# tasks/shares before touching the benchmark; the ask inserted in the same transaction
# immediately wakes the worker drain to prune any concurrent-delete seed.
#: Seeds missing `custom_benchmark_behind_forks` rows and queues worker asks.
_REFRESH = """CREATE FUNCTION refresh_behind_fork_asks(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    INSERT INTO custom_benchmark_behind_forks (benchmark_id, owner_id, has_updates)
        SELECT b.benchmark_id, b.owner_id, false
        FROM custom_benchmarks b
        WHERE b.benchmark_id = ANY(targets)
        ON CONFLICT DO NOTHING;
    INSERT INTO behind_fork_asks (benchmark_id)
        SELECT b.benchmark_id
        FROM custom_benchmarks b
        WHERE b.benchmark_id = ANY(targets);
END;
$$"""

#: Prunes `custom_benchmark_behind_forks` on benchmark deletion without an FK,
#: sharing the refresh advisory lock in id order so no concurrent upsert orphans rows.
_PRUNE = (
    """CREATE FUNCTION custom_benchmark_behind_forks_prune()
RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended('behind_forks:' || locked.benchmark_id::text, 0)
    )
    FROM (
        SELECT DISTINCT benchmark_id
        FROM custom_benchmark_behind_forks_old_rows
        ORDER BY benchmark_id
    ) locked;
    DELETE FROM custom_benchmark_behind_forks
        WHERE benchmark_id IN (
            SELECT benchmark_id FROM custom_benchmark_behind_forks_old_rows
        );
    RETURN NULL;
END;
$$""",
    """CREATE TRIGGER custom_benchmark_behind_forks_delete
    AFTER DELETE ON custom_benchmarks
    REFERENCING OLD TABLE AS custom_benchmark_behind_forks_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION custom_benchmark_behind_forks_prune()""",
)

_WAKE = f"""CREATE FUNCTION wake_behind_fork_asks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', '{BEHIND_FORK_SUBJECT}');
    RETURN NULL;
END;
$$"""

_WAKE_TRIGGER = """CREATE TRIGGER behind_fork_asks_wake
    AFTER INSERT ON behind_fork_asks
    FOR EACH STATEMENT EXECUTE FUNCTION wake_behind_fork_asks()"""

#: Initial backfill seeding every existing benchmark with a stored row.
BACKFILL_ROWS = """INSERT INTO custom_benchmark_behind_forks (
        benchmark_id, owner_id, has_updates
    )
    SELECT b.benchmark_id, b.owner_id, false
    FROM custom_benchmarks b
    ON CONFLICT DO NOTHING"""

#: Initial ask backfill for existing benchmarks holding an active owned fork.
BACKFILL_ASKS = """INSERT INTO behind_fork_asks (benchmark_id)
    SELECT DISTINCT b.benchmark_id
    FROM custom_benchmarks b
    JOIN custom_benchmark_tasks m ON m.benchmark_id = b.benchmark_id
    JOIN tasks f ON f.task_id = m.task_id AND f.digest = m.task_digest
    WHERE f.contributor_id = b.owner_id
        AND f.forked_from_digest IS NOT NULL
        AND f.superseded_by_task_id IS NULL"""


def behind_fork_sql() -> tuple[str, ...]:
    """Every statement installing behind-fork ask, prune, and wake triggers."""
    return (
        _REFRESH,
        *_PRUNE,
        _WAKE,
        _WAKE_TRIGGER,
        *(
            statement
            for table, named, columns in SOURCES
            for statement in trigger_sql(
                "behind_fork_asks", "benchmark_id", table, named, columns
            )
        ),
    )


async def _owner_principal(session: AsyncSession, owner_id: str) -> Principal | None:
    """Construct the active owner's Principal, or None if missing or inactive."""
    owner = await session.get(User, owner_id)
    if owner is None or not owner.is_active:
        return None
    return Principal(user_id=owner.user_id, role=Role(owner.role))


async def refresh_behind_forks(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> None:
    """Recompute `custom_benchmark_behind_forks` for each live benchmark in order."""
    ordered = sorted(set(benchmark_ids))
    if not ordered:
        return
    for benchmark_id in ordered:
        await session.execute(
            sa.text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('behind_forks:' || :id, 0))"
            ),
            {"id": str(benchmark_id)},
        )
        benchmark = await session.get(CustomBenchmark, benchmark_id)
        if benchmark is None:
            await session.execute(
                sa.delete(CustomBenchmarkBehindForks).where(
                    CustomBenchmarkBehindForks.benchmark_id == benchmark_id
                )
            )
            continue
        principal = await _owner_principal(session, benchmark.owner_id)
        if principal is None:
            value = False
        else:
            try:
                value = await has_behind_forks(session, principal, benchmark_id)
            except CustomBenchmarkNotFound:
                await session.execute(
                    sa.delete(CustomBenchmarkBehindForks).where(
                        CustomBenchmarkBehindForks.benchmark_id == benchmark_id
                    )
                )
                continue
        # Guard against a concurrent hard delete committing before this INSERT lands.
        stmt = insert(CustomBenchmarkBehindForks).from_select(
            ["benchmark_id", "owner_id", "has_updates"],
            sa.select(
                CustomBenchmark.benchmark_id,
                CustomBenchmark.owner_id,
                sa.literal(value),
            ).where(CustomBenchmark.benchmark_id == benchmark_id),
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[CustomBenchmarkBehindForks.benchmark_id],
                set_={
                    "owner_id": stmt.excluded.owner_id,
                    "has_updates": stmt.excluded.has_updates,
                },
                where=sa.or_(
                    CustomBenchmarkBehindForks.owner_id.is_distinct_from(
                        stmt.excluded.owner_id
                    ),
                    CustomBenchmarkBehindForks.has_updates.is_distinct_from(
                        stmt.excluded.has_updates
                    ),
                ),
            )
        )


async def drain_behind_fork_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Drain benchmark asks and pending member facts on the same worker wake."""
    async with factory() as session, session.begin():
        asks = (await session.execute(sa.select(BehindForkAsk))).scalars().all()
        if asks:
            await refresh_behind_forks(session, {row.benchmark_id for row in asks})
            served = sa.literal([row.ask_id for row in asks], sa.ARRAY(sa.BigInteger))
            await session.execute(
                sa.delete(BehindForkAsk).where(BehindForkAsk.ask_id == sa.any_(served))
            )
    # Do not mix benchmark advisory locks with fact row locks in one transaction.
    async with factory() as session, session.begin():
        replayed = await replay_member_fork_changes(session)
    # Replay commits pending rows before the ordered refresh locks its full set.
    async with factory() as session, session.begin():
        worked = await refresh_member_fork_facts(session)
    return bool(asks) or replayed or worked, False


async def behind_fork_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve behind-fork asks as commits arrive on the live-changes listener."""

    async def drain() -> tuple[bool, bool]:
        """Run one drain pass over waiting behind-fork asks."""
        return await drain_behind_fork_asks(factory)

    async def seed() -> None:
        """Queue missing facts once; pending facts survive any worker restart."""
        await seed_member_fork_facts(factory)

    queue = AskQueue("behind fork ask", BEHIND_FORK_SUBJECT, seed, drain)
    await serve_asks(queue, stop)
