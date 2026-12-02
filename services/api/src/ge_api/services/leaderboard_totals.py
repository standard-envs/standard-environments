"""Leaderboard totals per (owner, pool, configuration, task), rewritten in the score
drain's commit for each owner whose boards hold the scored family (STA-125)."""

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import CustomBenchmark, LeaderboardTaskTotals, Task
from ge_api.services.analyze_stats import Family, returned_parents
from ge_api.services.dataset_leaderboard import RoundScope, community_scope
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_groups import group_evidence, private_group_scope
from ge_api.services.leaderboard_scoring import kept_samples

#: The columns `totals_select` returns, in its order.
TOTALS_COLUMNS = (
    "owner_kind",
    "owner_id",
    "round_pool",
    "config_digest",
    "task_key",
    "attempts",
    "successes",
    "rewards",
    "trial_ids",
    "root_trial_ids",
    "judges",
)


def family_key(org: str, name: str) -> str:
    """A family's totals key, `org/name`."""
    return f"{org}/{name}"


def family_slots(scope: RoundScope, family: Family) -> RoundScope:
    """*scope* kept to the slots of *family*'s tasks before its rounds are numbered, so
    a drain numbers that family's history and not the owner's whole."""
    slots = sa.select(Task.task_id).where(Task.org == family[0], Task.name == family[1])
    slot = scope.slot_task_id

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """*scope*'s rounds in *family*'s slots."""
        return scope.restrict_rounds(statement, root_agent_job).where(slot.in_(slots))

    return replace(scope, restrict_rounds=rounds)


def totals_select(
    evidence: sa.CTE, owner: tuple[str, UUID], family: Family
) -> sa.Select[Any]:
    """*family*'s totals per pool and configuration digest over its slots' *evidence*,
    each kept attempt listed in round order, as `TOTALS_COLUMNS`."""
    samples = sa.select(evidence, sa.literal(0).label("match_order")).cte(
        "totals_samples"
    )
    kept = kept_samples(samples, samples.c.round_pool, samples.c.config_digest)
    order = (kept.c.sample_rank, kept.c.match_order)

    def in_order(column: Any) -> Any:
        """*column* over the kept attempts, in round order."""
        return sa.func.array_agg(aggregate_order_by(column, *order))

    return sa.select(
        sa.literal(owner[0], sa.Text),
        sa.literal(owner[1], sa.Uuid),
        kept.c.round_pool,
        kept.c.config_digest,
        sa.literal(family_key(*family), sa.Text),
        sa.func.count(),
        sa.func.count().filter(kept.c.solved.is_(True)),
        in_order(kept.c.reward),
        in_order(kept.c.trial_id),
        in_order(kept.c.root_trial_id),
        sa.func.jsonb_agg(aggregate_order_by(kept.c.judge, *order)),
    ).group_by(kept.c.round_pool, kept.c.config_digest)


async def owner_scope(
    session: AsyncSession, kind: str, owner_id: UUID
) -> RoundScope | None:
    """The rounds an owner's builder reads: a benchmark's as its owner, a dataset's
    community pool; None once the benchmark or its owner left."""
    if kind == "dataset":
        return community_scope(owner_id)
    benchmark = await session.get(CustomBenchmark, owner_id)
    if benchmark is None:
        return None
    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if owner is None:
        return None
    return private_group_scope(benchmark.benchmark_id, benchmark.owner_id, owner)


async def store_task_totals(
    session: AsyncSession, held: Mapping[tuple[str, UUID], Collection[Family]]
) -> None:
    """Rewrite each owner's totals of its *held* families and their returned forks'
    parents, so a regrade, a removal and a fork's round land as a full read counts."""
    if not held:
        return
    parents = await returned_parents(
        session, {f for fams in held.values() for f in fams}
    )
    # Review finding (PR 3077, bound this per-owner loop) stands as decided: the drain
    # already locks, reads and asks a rebuild of each owner here (`mark_family_boards`);
    # this adds one delete and one family-narrowed insert each, `totals_ms` times it,
    # and a work budget is a cap Code rule 12 allows only after a recorded incident.
    for kind, owner_id in sorted(held):
        families = held[kind, owner_id]
        filled = sorted({*families, *(p for f in families for p in parents.get(f, ()))})
        await session.execute(
            sa.delete(LeaderboardTaskTotals).where(
                LeaderboardTaskTotals.owner_kind == kind,
                LeaderboardTaskTotals.owner_id == owner_id,
                LeaderboardTaskTotals.task_key
                == sa.any_(text_array(family_key(*f) for f in filled)),
            )
        )
        # Review finding (#3077, a member edit leaves these stale) does not hold: the
        # scope reads the benchmark's run groups, never its member list, and `_holdings`
        # names a benchmark by its run groups too, so the drain keeps every family.
        scope = await owner_scope(session, kind, owner_id)
        if scope is None:
            continue
        for slot_family in filled:
            evidence = group_evidence(family_slots(scope, slot_family))
            totals = totals_select(evidence, (kind, owner_id), slot_family)
            await session.execute(
                sa.insert(LeaderboardTaskTotals).from_select(TOTALS_COLUMNS, totals)
            )
