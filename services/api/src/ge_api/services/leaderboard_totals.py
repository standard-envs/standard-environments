"""Leaderboard totals per (owner, pool, configuration, task), rewritten in the score
drain's commit (STA-125) and folded back into the evidence they hold (STA-136)."""

import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardModelSettings,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    LeaderboardTotalsCreator,
    RunGroup,
    ScoreRefreshQueue,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.services.analyze_stats import BOARD_OWNERS, Family, returned_parents
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    community_scope,
    creator_private_families,
    creator_scope,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_groups import group_evidence, private_group_scope
from ge_api.services.leaderboard_scoring import ranked_samples
from ge_api.services.lock_order import held_owners, lock_owners
from ge_api.services.run_group_membership import group_job_membership

logger = logging.getLogger(__name__)

#: A totals owner: its kind, its id, and a dataset creator's id ("" for its own scope).
Owner = tuple[str, UUID, str]

#: Each per-attempt array and the evidence column it holds, in `TOTALS_COLUMNS` order.
ATTEMPTS = (
    ("rewards", "reward"),
    ("solved", "solved"),
    ("trial_ids", "trial_id"),
    ("root_trial_ids", "root_trial_id"),
    ("order_started_at", "order_started_at"),
    ("root_agent_job_ids", "root_agent_job_id"),
    ("root_finished_at", "root_finished_at"),
    ("task_ids", "task_id"),
    ("ran_task_ids", "ran_task_id"),
    ("task_orgs", "task_org"),
    ("family_names", "family_name"),
    ("executed_versions", "executed_version"),
    ("task_digests", "task_digest"),
    ("task_names", "task_name"),
    ("job_ids", "job_id"),
)

#: Attempts in sample order, as `numbered_stored_trials` ranks them, trial id last.
SAMPLE_ORDER = (
    "order_started_at",
    "root_agent_job_id",
    "root_finished_at",
    "root_trial_id",
    "trial_id",
)

#: `group_evidence` columns no reader reads, which the totals do not keep.
UNREAD_EVIDENCE = frozenset(
    {
        "credential_source",
        "contributor_user_id",
        "is_outdated",
        "finished_at",
        "round_number",
        "task_version",
    }
)

#: The columns `totals_select` returns, in its order.
TOTALS_COLUMNS = (
    "owner_kind",
    "owner_id",
    "creator",
    "round_pool",
    "config_digest",
    "task_key",
    "config",
    "attempts",
    "successes",
    *(stored for stored, _ in ATTEMPTS),
    "judges",
    "writer_version",
)

#: The `writer_version` this code writes; a row below it is unstored until stored whole:
#: 1 from pods skipping unmarked holders, 2 from STA-155's overlap with them (12-03).
WRITER_VERSION = 3

#: The creator state version this code writes; rows below it read as unstored (STA-326).
CREATOR_WRITER_VERSION = 1


def family_key(org: str, name: str) -> str:
    """A family's totals key, `org/name`."""
    return f"{org}/{name}"


def family_slots(scope: RoundScope, families: Collection[Family]) -> RoundScope:
    """*scope* kept to the slots of *families*' tasks before its rounds are numbered, so
    a drain numbers those families' history and not the owner's whole."""
    named = sorted(families)
    orgs, names = text_array(o for o, _ in named), text_array(n for _, n in named)
    slots = sa.select(Task.task_id).where(in_arrays((Task.org, Task.name), orgs, names))
    slot = scope.slot_task_id

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """*scope*'s rounds in *families*' slots."""
        return scope.restrict_rounds(statement, root_agent_job).where(slot.in_(slots))

    return replace(scope, restrict_rounds=rounds)


def keyed_evidence(evidence: sa.CTE) -> sa.CTE:
    """*evidence* with each attempt's sample order, the task it ran, and its slot's
    family as `task_key` (`family_key` in SQL)."""
    slot = aliased(Task, name="totals_slot_task")
    return (
        sa.select(
            evidence,
            TrialOutcome.order_started_at,
            TrialOutcome.root_agent_job_id,
            TrialOutcome.root_finished_at,
            Trial.task_id.label("ran_task_id"),
            sa.func.concat(slot.org, "/", slot.name).label("task_key"),
        )
        .join(TrialOutcome, TrialOutcome.trial_id == evidence.c.trial_id)
        .join(Trial, Trial.trial_id == evidence.c.trial_id)
        .join(slot, slot.task_id == evidence.c.task_id)
        .cte("totals_evidence")
    )


def totals_select(evidence: sa.CTE, owner: Owner) -> sa.Select[Any]:
    """Each pool, configuration and slot family's eligible attempts in *evidence*
    (`keyed_evidence` rows) in sample order, with its kept and solved counts."""
    order = tuple(evidence.c[name] for name in SAMPLE_ORDER)
    samples = sa.select(
        *(column for column in evidence.c if column.name != "sample_rank"),
        sa.func.row_number().over(order_by=order).label("sample_rank"),
        sa.literal(0).label("match_order"),
    ).cte("totals_samples")
    keys = ("round_pool", "config_digest", "task_key")
    # A returned fork's trial fills its own and its parent's slot (`run_family`), so a
    # root is kept per family, as a family-narrowed rewrite keeps it.
    rows = ranked_samples(
        samples, *(samples.c[key] for key in keys), name="totals_root"
    ).c
    kept = rows.root_rank == 1

    def in_order(column: Any) -> Any:
        """*column* over the attempts, in sample order."""
        return sa.func.array_agg(aggregate_order_by(column, rows.sample_rank))

    # Counted beside the arrays: joining two groupings reran one of them for each row of
    # the other, 18.6 s of a 40.4 s read (2026-12-24). A digest has one config.
    return sa.select(
        sa.literal(owner[0], sa.Text).label("owner_kind"),
        sa.literal(owner[1], sa.Uuid).label("owner_id"),
        sa.literal(owner[2], sa.Text).label("creator"),
        *(rows[key] for key in keys),
        rows.config,
        sa.func.count().filter(kept).label("attempts"),
        sa.func.count().filter(kept, rows.solved.is_(True)).label("successes"),
        *(in_order(rows[source]).label(stored) for stored, source in ATTEMPTS),
        sa.func.jsonb_agg(aggregate_order_by(rows.judge, rows.sample_rank)).label(
            "judges"
        ),
        sa.literal(WRITER_VERSION, sa.SmallInteger).label("writer_version"),
    ).group_by(*(rows[key] for key in keys), rows.config)


def stored_evidence(totals: sa.FromClause) -> sa.CTE:
    """The attempts *totals* rows hold, numbered in sample order, with the columns of
    `group_evidence` a reader reads, so it scores them as it scores live evidence."""
    # Review finding (#3118, nothing calls this) does not hold: STA-155 moves the builds
    # and STA-156 the reads onto it (analyze-board.md); it leaves out `UNREAD_EVIDENCE`,
    # the columns no reader selects, as the fold test checks.
    table = LeaderboardTaskTotals.__table__.c
    attempt = (
        sa.func.unnest(*(totals.c[stored] for stored, _ in ATTEMPTS))
        .table_valued(
            *(
                sa.column(name, cast(sa.ARRAY[Any], table[stored].type).item_type)
                for stored, name in ATTEMPTS
            ),
            with_ordinality="position",
        )
        .render_derived(name="attempt")
    )
    judge = totals.c.judges.op("->", return_type=JSONB)(
        sa.cast(attempt.c.position, sa.Integer) - 1
    )
    return (
        sa.select(
            totals.c.round_pool,
            totals.c.config_digest,
            totals.c.config,
            *(attempt.c[name] for _, name in ATTEMPTS),
            judge.label("judge"),
            # Review finding (#3118, partition this rank) does not hold: live evidence
            # ranks by the same unpartitioned `row_number` (`dataset_leaderboard`), and
            # `kept_samples` and `score_samples` order by it only in partitions.
            sa.func.row_number()
            .over(order_by=tuple(attempt.c[name] for name in SAMPLE_ORDER))
            .label("sample_rank"),
        )
        .select_from(totals)
        .join(attempt, sa.true())
        .cte("stored_evidence")
    )


def attempt_counts(
    totals: sa.FromClause, *, include_regrades: bool = False
) -> sa.Select[Any]:
    """Count attempts per pool and executed family, optionally collecting regrade
    task ids (`ran_task_id != slot_task_id`) in the same pass."""
    if not include_regrades:
        attempt = (
            sa.func.unnest(totals.c.task_orgs, totals.c.family_names)
            .table_valued(sa.column("org", sa.Text), sa.column("name", sa.Text))
            .render_derived(name="attempt")
        )
        keys = (totals.c.round_pool, attempt.c.org, attempt.c.name)
        return (
            sa.select(*keys, sa.func.count().label("attempts"))
            .select_from(totals)
            .join(attempt, sa.true())
            .group_by(*keys)
        )
    attempt = (
        sa.func.unnest(
            totals.c.task_orgs,
            totals.c.family_names,
            totals.c.task_ids,
            totals.c.ran_task_ids,
        )
        .table_valued(
            sa.column("org", sa.Text),
            sa.column("name", sa.Text),
            sa.column("slot_task_id", sa.Uuid),
            sa.column("ran_task_id", sa.Uuid),
        )
        .render_derived(name="attempt")
    )
    keys = (totals.c.round_pool, attempt.c.org, attempt.c.name)
    regraded = (
        sa.func.array_agg(sa.distinct(attempt.c.ran_task_id))
        .filter(attempt.c.ran_task_id != attempt.c.slot_task_id)
        .label("regraded_task_ids")
    )
    return (
        sa.select(*keys, sa.func.count().label("attempts"), regraded)
        .select_from(totals)
        .join(attempt, sa.true())
        .group_by(*keys)
    )


async def folded_evidence(session: AsyncSession, owner: Owner) -> sa.CTE | None:
    """*owner*'s stored attempts as `group_evidence` reads them; None (read live) while
    the owner is unstored."""
    totals = await folded_totals(session, owner)
    return None if totals is None else stored_evidence(totals)


async def folded_totals(session: AsyncSession, owner: Owner) -> sa.Subquery | None:
    """*owner*'s stored totals rows, a creator's row per family else the community's;
    None while the owner is unstored."""
    kind, owner_id, creator = owner
    if not await stored_owners(session, [(kind, owner_id, "")]):
        return None
    # Review finding (#3420, separate check races fold read) does not hold: reads run
    # READ COMMITTED like `stored_owners`/prior `_private_gaps`, and CTE gating would
    # drop rows instead of `None` live fallback; a concurrent score commit is either
    # pre-drain (not in `trial_outcomes` either) or drained (in totals, STA-326).
    if creator and not await stored_creators(session, [owner], require_drained=True):
        return None
    totals = LeaderboardTaskTotals
    own = sa.select(totals).where(
        totals.owner_kind == kind, totals.owner_id == owner_id, totals.creator == ""
    )
    if creator:
        mine = aliased(LeaderboardTaskTotals, name="creator_totals")
        held = (
            sa.select(mine.task_key)
            .where(
                mine.owner_kind == kind,
                mine.owner_id == owner_id,
                mine.creator == creator,
                mine.task_key == totals.task_key,
            )
            .exists()
        )
        pool = own.where(~held).union_all(
            sa.select(totals).where(
                totals.owner_kind == kind,
                totals.owner_id == owner_id,
                totals.creator == creator,
            )
        )
        return pool.subquery("folded_totals")
    return own.subquery("folded_totals")


async def owner_attempts(
    session: AsyncSession, owner: Owner, *, include_regrades: bool = False
) -> sa.Select[Any] | None:
    """`attempt_counts` of *owner*'s stored totals, or of its live evidence while it is
    unstored, as an owner with no eligible attempt always is; None once it left."""
    totals = await folded_totals(session, owner)
    if totals is not None:
        return attempt_counts(totals, include_regrades=include_regrades)
    scope = await owner_scope(session, owner)
    if scope is None:
        return None
    evidence = group_evidence(scope)
    live = evidence.c
    org, name = live.task_org, live.family_name
    if not include_regrades:
        return sa.select(
            live.round_pool,
            org.label("org"),
            name.label("name"),
            sa.func.count().label("attempts"),
        ).group_by(live.round_pool, org, name)
    regraded = (
        sa.func.array_agg(sa.distinct(Trial.task_id))
        .filter(Trial.task_id != live.task_id)
        .label("regraded_task_ids")
    )
    return (
        sa.select(
            live.round_pool,
            org.label("org"),
            name.label("name"),
            sa.func.count().label("attempts"),
            regraded,
        )
        .select_from(evidence)
        .join(Trial, Trial.trial_id == live.trial_id)
        .group_by(live.round_pool, org, name)
    )


async def owner_regrade_tasks(
    session: AsyncSession,
    owner: Owner,
    pools: Collection[str],
    *,
    stored: bool | None = None,
    scope: RoundScope | None = None,
) -> set[UUID]:
    """Return executed task ids of regrades (`ran_task_id != slot_task_id`) in
    *owner*'s evidence restricted to *pools*."""
    listed = sorted(set(pools))
    if not listed:
        return set()
    if stored is None:
        totals = await folded_totals(session, owner)
    elif stored:
        kind, owner_id, creator = owner
        totals = (
            sa.select(LeaderboardTaskTotals)
            .where(
                LeaderboardTaskTotals.owner_kind == kind,
                LeaderboardTaskTotals.owner_id == owner_id,
                LeaderboardTaskTotals.creator == creator,
            )
            .subquery("folded_totals")
        )
    else:
        totals = None
    if totals is not None:
        attempt = (
            sa.func.unnest(totals.c.task_ids, totals.c.ran_task_ids)
            .table_valued(
                sa.column("slot_task_id", sa.Uuid),
                sa.column("ran_task_id", sa.Uuid),
            )
            .render_derived(name="attempt")
        )
        statement = (
            sa.select(attempt.c.ran_task_id)
            .select_from(totals)
            .join(attempt, sa.true())
            .where(
                totals.c.round_pool == sa.any_(text_array(listed)),
                attempt.c.ran_task_id != attempt.c.slot_task_id,
            )
            .distinct()
        )
        return set(await session.scalars(statement))
    resolved = scope or await owner_scope(session, owner)
    if resolved is None:
        return set()
    evidence = group_evidence(resolved)
    live = evidence.c
    statement = (
        sa.select(Trial.task_id)
        .select_from(evidence)
        .join(Trial, Trial.trial_id == live.trial_id)
        .where(
            live.round_pool == sa.any_(text_array(listed)),
            Trial.task_id != live.task_id,
        )
        .distinct()
    )
    return set(await session.scalars(statement))


async def reader_folded_evidence(
    session: AsyncSession, benchmark_id: UUID
) -> sa.CTE | None:
    """A benchmark's ordinary readers' attempts: the owner's rows outside the families
    their answer replaces, then their own rows; None unless that answer is fresh."""
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
    from ge_api.services.reader_changes import reader_fresh

    manifest = LeaderboardTotalsAudience
    # One statement, so the replaced families are those the freshness check saw.
    replaced = await session.scalar(
        sa.select(manifest.replaced_keys).where(
            manifest.benchmark_id == benchmark_id,
            manifest.audience == ORDINARY_AUDIENCE,
            reader_fresh(benchmark_id),
        )
    )
    if replaced is None:
        return None
    totals = LeaderboardTaskTotals
    held = (totals.owner_kind == "benchmark", totals.owner_id == benchmark_id)
    pool = sa.select(totals).where(
        *held, totals.creator == "", totals.task_key.not_in(replaced)
    )
    readers = sa.select(totals).where(*held, totals.creator == ORDINARY_AUDIENCE)
    return stored_evidence(pool.union_all(readers).subquery("reader_folded_totals"))


async def owner_scope(session: AsyncSession, owner: Owner) -> RoundScope | None:
    """The rounds an owner's builder reads: a benchmark's as its owner, a dataset's
    pool or a creator's own pool; None once the benchmark or its owner left."""
    kind, owner_id, creator = owner
    if kind == "dataset":
        return (
            creator_scope(owner_id, creator) if creator else community_scope(owner_id)
        )
    benchmark = await session.get(CustomBenchmark, owner_id)
    if benchmark is None:
        return None
    principal = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if principal is None:
        return None
    return private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)


async def with_creators(
    session: AsyncSession,
    owners: Iterable[tuple[str, UUID]],
    pools: Iterable[UUID] = (),
) -> list[Owner]:
    """*owners* in their own scope, and the creator of each custom group or setup on a
    dataset among them or *pools* in that creator's pool (`creator_scope`), sorted."""
    held = set(owners)
    datasets = sorted(
        {*pools, *(owner_id for kind, owner_id in held if kind == "dataset")}
    )
    creators: set[tuple[UUID, str]] = set()
    for table in (LeaderboardGroup, LeaderboardModelSettings) if datasets else ():
        creators |= {
            (dataset_id, creator)
            for dataset_id, creator in await session.execute(
                sa.select(table.dataset_id, table.created_by)
                .where(
                    table.dataset_id.in_(datasets),
                    table.kind == "custom",
                    table.created_by.is_not(None),
                )
                .distinct()
            )
        }
    return sorted(
        {(kind, owner_id, "") for kind, owner_id in held}
        | {("dataset", dataset_id, creator) for dataset_id, creator in creators}
    )


async def stored_owners(session: AsyncSession, owners: Iterable[Owner]) -> set[Owner]:
    """Those of *owners* with totals rows, each written at `WRITER_VERSION` or later."""
    key = (
        LeaderboardTaskTotals.owner_kind,
        LeaderboardTaskTotals.owner_id,
        LeaderboardTaskTotals.creator,
    )
    wanted = sorted(set(owners))
    if not wanted:
        return set()
    return {
        (kind, owner_id, creator)
        for kind, owner_id, creator in await session.execute(
            sa.select(*key)
            .where(sa.tuple_(*key).in_(wanted))
            .group_by(*key)
            .having(sa.func.min(LeaderboardTaskTotals.writer_version) >= WRITER_VERSION)
        )
    }


def _dataset_queued(dataset_id: sa.SQLColumnExpression[UUID]) -> sa.ColumnElement[bool]:
    """Whether *dataset_id* holds a member family, or a returned fork's parent, with a
    pending or failed row in `score_refresh_queue`."""
    member = aliased(Task, name="queued_member_task")
    fork = aliased(Task, name="queued_fork_task")
    direct = (
        sa.select(1)
        .select_from(ScoreRefreshQueue)
        .join(
            member,
            sa.and_(
                member.org == ScoreRefreshQueue.task_org,
                member.name == ScoreRefreshQueue.task_name,
            ),
        )
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id == member.task_id,
            ),
        )
        .exists()
    )
    returned = (
        sa.select(1)
        .select_from(ScoreRefreshQueue)
        .join(
            fork,
            sa.and_(
                fork.org == ScoreRefreshQueue.task_org,
                fork.name == ScoreRefreshQueue.task_name,
            ),
        )
        .join(TaskRunReturn, TaskRunReturn.fork_task_id == fork.task_id)
        .join(
            member,
            sa.and_(
                member.org == TaskRunReturn.parent_org,
                member.name == TaskRunReturn.parent_name,
            ),
        )
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id == member.task_id,
            ),
        )
        .exists()
    )
    return sa.or_(direct, returned)


async def stored_creators(
    session: AsyncSession,
    creators: Iterable[Owner],
    *,
    require_drained: bool = False,
) -> set[Owner]:
    """Those of *creators* with a stored state row at `CREATOR_WRITER_VERSION` or
    later; with *require_drained*, also excluding any dataset with a queued drain."""
    wanted = sorted(
        {(owner_id, creator) for _, owner_id, creator in creators if creator}
    )
    if not wanted:
        return set()
    if len(wanted) == 1:
        dataset_id, creator = wanted[0]
        match: sa.ColumnElement[bool] = sa.and_(
            LeaderboardTotalsCreator.dataset_id == dataset_id,
            LeaderboardTotalsCreator.creator == creator,
        )
    else:
        match = in_arrays(
            (LeaderboardTotalsCreator.dataset_id, LeaderboardTotalsCreator.creator),
            uuid_array(dataset_id for dataset_id, _ in wanted),
            text_array(creator for _, creator in wanted),
        )
    statement = sa.select(
        LeaderboardTotalsCreator.dataset_id, LeaderboardTotalsCreator.creator
    ).where(match, LeaderboardTotalsCreator.writer_version >= CREATOR_WRITER_VERSION)
    if require_drained:
        statement = statement.where(
            ~_dataset_queued(LeaderboardTotalsCreator.dataset_id)
        )
    return {
        ("dataset", dataset_id, creator)
        for dataset_id, creator in await session.execute(statement)
    }


async def _mark_creators_stored(
    session: AsyncSession, creators: Iterable[Owner]
) -> None:
    """Upsert each creator's state row at `CREATOR_WRITER_VERSION` in one statement."""
    wanted = sorted(
        {(owner_id, creator) for _, owner_id, creator in creators if creator}
    )
    if not wanted:
        return
    rows = (
        sa.func.unnest(
            uuid_array(dataset_id for dataset_id, _ in wanted),
            text_array(creator for _, creator in wanted),
        )
        .table_valued(sa.column("dataset_id", sa.Uuid), sa.column("creator", sa.Text))
        .render_derived(name="creator_state")
    )
    statement = pg_insert(LeaderboardTotalsCreator).from_select(
        ["dataset_id", "creator", "writer_version"],
        sa.select(
            rows.c.dataset_id,
            rows.c.creator,
            sa.literal(CREATOR_WRITER_VERSION, sa.SmallInteger),
        ),
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["dataset_id", "creator"],
            set_={
                "writer_version": statement.excluded.writer_version,
                "updated_at": sa.func.now(),
            },
        )
    )


async def private_families(
    session: AsyncSession,
    creators: Collection[Owner],
    families: Collection[Family] | None = None,
) -> dict[Owner, set[Family]]:
    """The families, of *families* or all, where each of *creators* holds a private
    trial on their dataset, the only ones whose pool differs from the community's."""
    if not creators or (families is not None and not families):
        return {}
    pairs = sorted({(owner_id, creator) for _, owner_id, creator in creators})
    found: dict[Owner, set[Family]] = {}
    for dataset_id, creator, org, name in await session.execute(
        creator_private_families(pairs, families)
    ):
        found.setdefault(("dataset", dataset_id, creator), set()).add((org, name))
    return found


async def _benchmarks_with_eligible_outcomes(
    session: AsyncSession,
    benchmark_families: Mapping[UUID, Collection[Family] | None],
) -> set[UUID]:
    """Benchmarks in *benchmark_families* holding any eligible `TrialOutcome` on a
    launched job of their scope (guaranteed superset of `group_evidence`)."""
    if not benchmark_families:
        return set()
    whole = sorted(b for b, fams in benchmark_families.items() if fams is None)
    narrowed = [
        (b, org, name)
        for b, fams in sorted(benchmark_families.items())
        if fams is not None
        for org, name in sorted(fams)
    ]
    all_ids = sorted(set(whole) | {b for b, _, _ in narrowed})
    if not all_ids:
        return set()
    groups = sa.select(RunGroup.group_id).where(
        RunGroup.custom_benchmark_id == sa.any_(uuid_array(all_ids))
    )
    launched = group_job_membership(group_ids=groups)
    base = (
        sa.select(RunGroup.custom_benchmark_id)
        .select_from(RunGroup)
        .join(launched, launched.c.group_id == RunGroup.group_id)
        .join(
            TrialOutcome,
            sa.and_(
                TrialOutcome.root_agent_job_id == launched.c.job_id,
                TrialOutcome.eligible,
            ),
        )
    )
    arms: list[sa.Select[tuple[UUID | None]]] = []
    if whole:
        arms.append(
            base.where(RunGroup.custom_benchmark_id == sa.any_(uuid_array(whole)))
        )
    if narrowed:
        arms.append(
            base.join(Task, Task.task_id == launched.c.task_id).where(
                in_arrays(
                    (RunGroup.custom_benchmark_id, Task.org, Task.name),
                    uuid_array(b for b, _, _ in narrowed),
                    text_array(org for _, org, _ in narrowed),
                    text_array(name for _, _, name in narrowed),
                )
            )
        )
    query = arms[0].distinct() if len(arms) == 1 else sa.union(*arms)
    return {b for b in (await session.scalars(query)).all() if b is not None}


async def store_owner_totals(
    session: AsyncSession,
    owner: Owner,
    families: Collection[Family] | None,
    *,
    skip_insert: bool = False,
) -> bool:
    """Rewrite *owner*'s totals of *families*, every family when None, in one delete and
    a read of its scope; returns whether that read held an attempt to store."""
    kind, owner_id, creator = owner
    held = [
        LeaderboardTaskTotals.owner_kind == kind,
        LeaderboardTaskTotals.owner_id == owner_id,
        LeaderboardTaskTotals.creator == creator,
    ]
    if families is not None:
        keys = text_array(family_key(*family) for family in sorted(families))
        held.append(LeaderboardTaskTotals.task_key == sa.any_(keys))
    await session.execute(sa.delete(LeaderboardTaskTotals).where(*held))
    if skip_insert:
        return False
    # Review finding (#3077, a member edit leaves these stale) does not hold: the
    # scope reads the benchmark's run groups, never its member list, and `_holdings`
    # names a benchmark by its run groups too, so the drain keeps every family.
    scope = await owner_scope(session, owner)
    if scope is None:
        return False
    wrote = False
    for totals in scope_totals(scope, owner, families):
        made = await session.execute(
            sa.insert(LeaderboardTaskTotals).from_select(TOTALS_COLUMNS, totals)
        )
        wrote |= bool(made.rowcount)  # type: ignore[attr-defined]
    return wrote


def scope_totals(
    scope: RoundScope, owner: Owner, families: Collection[Family] | None
) -> list[sa.Select[Any]]:
    """*owner*'s totals over *scope*: one select over *families*, its rounds numbered
    in their slots, or over every family when it is None; no select for no family."""
    if families is not None:
        if not families:
            return []
        # One select each held a benchmark's owner lock 859 s for 177 (2026-12-24).
        scope = family_slots(scope, families)
    return [totals_select(keyed_evidence(group_evidence(scope)), owner)]


async def store_task_totals(
    session: AsyncSession,
    held: Mapping[tuple[str, UUID], Collection[Family]],
    scored: Collection[Family] = (),
) -> None:
    """Rewrite each owner's *held* families, each holder's *scored* ones, their forks'
    parents, an unstored owner whole, and each holding dataset's creators."""
    asked = {*scored, *(f for fams in held.values() for f in fams)}
    if not asked:
        return
    parents = await returned_parents(session, asked)
    filled = {
        owner: {*fams, *(p for f in fams for p in parents.get(f, ()))}
        for owner, fams in held.items()
    }
    # A creator's own run marks no board where no group of theirs compares the family,
    # yet their pool counts it; the drain has locked every dataset holding it already.
    # Review finding (#3118, a dataset newly holding the family raises here) does not
    # hold: publishing a dataset task drains its families under their family locks
    # (`project_then_mark`), which this drain holds; a fork's parent has the window each
    # later family's `mark_family_boards` lock already has.
    every = {*asked, *(p for f in asked for p in parents.get(f, ()))}
    holdings = {
        board.kind: await board.holdings(session, every, None) for board in BOARD_OWNERS
    }
    pools = holdings["dataset"]
    await lock_owners(session, sorted(pools))
    # A holder whose boards a score marks none of still folds the family (#3118 review);
    # one holding it only since the drain's owner locks holds no attempt of it yet.
    counted = {*scored, *(p for f in scored for p in parents.get(f, ()))}
    unmarked = {
        (kind, owner_id): mine
        for kind, found in holdings.items()
        for owner_id in held_owners(session, found)
        if (kind, owner_id) not in filled and (mine := found[owner_id] & counted)
    }
    # An unstored one reads live until stored whole, so storing it each score is waste.
    rowed = await stored_owners(session, [(*owner, "") for owner in unmarked])
    # Review finding (#3304, rewrite only holders that can count the run) does not hold:
    # the drain already locks every holder (`mark_family_boards`) and rewrites every
    # holding dataset, and a rewrite recomputes only the owner's own scope.
    filled.update((o, mine) for o, mine in unmarked.items() if (*o, "") in rowed)
    owners = await with_creators(session, filled, pools)
    creators = [owner for owner in owners if owner[2]]
    owners = [owner for owner in owners if not owner[2]]
    stored = await stored_owners(session, owners)
    # Imported here because the readers' module imports this one (STA-878b).
    from ge_api.services import benchmark_reader_totals as readers

    # A benchmark's readers' answer is judged before its owner's rows move (ADR-0056).
    holders = {
        owner_id: mine
        for (kind, owner_id), mine in (*unmarked.items(), *filled.items())
        if kind == "benchmark"
    }
    # Review finding (local review, leave out unmarked owners with no rows) does not
    # hold: their readers can hold rows the owner lacks and no owner write moves its
    # generation, so a skipped narrowed write leaves a covered manifest on stale rows.
    before = await readers.states_before(session, holders)
    rewritten: dict[UUID, bool] = {
        owner[1]: owner not in stored for owner in owners if owner[0] == "benchmark"
    }
    writes = readers.reader_writes(before, holders, rewritten)
    probe: dict[UUID, set[Family] | None] = {}
    for owner in owners:
        if owner[0] == "benchmark":
            probe[owner[1]] = (
                set(filled.get(owner[:2], ())) if owner in stored else None
            )
    for benchmark_id, write_fams in writes.items():
        if write_fams is None or probe.get(benchmark_id, set()) is None:
            probe[benchmark_id] = None
        else:
            existing_fams = probe.get(benchmark_id)
            probe[benchmark_id] = (existing_fams or set()) | set(write_fams)
    active_benchmarks = (
        await _benchmarks_with_eligible_outcomes(session, probe) if probe else set()
    )
    # Review finding (PR 3077, bound this per-owner loop) stands as decided: the drain
    # already locks, reads and asks a rebuild of each owner here (`mark_family_boards`);
    # this adds one delete and one family-narrowed insert each, `totals_ms` times it,
    # and a work budget is a cap Code rule 12 allows only after a recorded incident.
    for owner in owners:
        families = set(filled.get(owner[:2], ()))
        # Review finding (#3118, an empty owner is read whole each time) does not hold:
        # a whole store leaves an owner rowless only when its scope has no attempt, so
        # that read returns nothing; asking first (`_storable`) costs each drain a read.
        target = families if owner in stored else None
        if owner[0] == "benchmark" and owner[1] not in active_benchmarks:
            await store_owner_totals(session, owner, target, skip_insert=True)
        else:
            await store_owner_totals(session, owner, target)
    # A holder whose state was never read may be covered, so if left it is uncovered.
    empty_benchmarks = writes.keys() - active_benchmarks
    if empty_benchmarks:
        await readers.store_readers(
            session,
            writes,
            unread=holders.keys() - before.keys(),
            first_coverage=readers.first_coverage_writes(before, writes),
            empty_benchmarks=empty_benchmarks,
        )
    else:
        await readers.store_readers(
            session,
            writes,
            unread=holders.keys() - before.keys(),
            first_coverage=readers.first_coverage_writes(before, writes),
        )
    wanted = {
        owner_id: {*filled.get(("dataset", owner_id), ()), *pools.get(owner_id, ())}
        for _, owner_id, _ in creators
    }
    await _store_creators(session, creators, wanted)


async def _store_creators(
    session: AsyncSession,
    creators: Collection[Owner],
    asked: Mapping[UUID, Collection[Family]],
) -> None:
    """Rewrite each stored creator's *asked* private families, drop the rest, and sync
    any unstored creator whole so their state row stays current."""
    # Review finding (STA-254 pre-push, a creator who left keeps stale rows) does not
    # hold: no build names a creator `with_creators` no longer lists, a read reads them
    # live (`dataset_read_evidence`), and their return deletes their rows
    # (`unstore_new_creator`) before the rebuild stores them again.
    if not creators:
        return
    synced = await stored_creators(session, creators)
    kept = [owner for owner in creators if owner in synced]
    unstored = [owner for owner in creators if owner not in synced]
    if kept:
        kept_datasets = {owner[1] for owner in kept}
        kept_asked = {
            owner_id: fams
            for owner_id, fams in asked.items()
            if owner_id in kept_datasets
        }
        every = {family for families in kept_asked.values() for family in families}
        private = await private_families(session, kept, every)
        pairs = sorted(
            {
                (owner_id, family_key(*f))
                for owner_id, fams in kept_asked.items()
                for f in fams
            }
        )
        if pairs:
            await session.execute(
                sa.delete(LeaderboardTaskTotals).where(
                    LeaderboardTaskTotals.owner_kind == "dataset",
                    LeaderboardTaskTotals.creator != "",
                    in_arrays(
                        (
                            LeaderboardTaskTotals.owner_id,
                            LeaderboardTaskTotals.task_key,
                        ),
                        uuid_array(owner_id for owner_id, _ in pairs),
                        text_array(key for _, key in pairs),
                    ),
                )
            )
        for owner, families in sorted(private.items()):
            if mine := families & set(kept_asked.get(owner[1], ())):
                await store_owner_totals(session, owner, mine)
        await _mark_creators_stored(session, kept)
    if unstored:
        await _sync_unstored_creators(session, unstored)


async def unstore_new_creator(
    session: AsyncSession, dataset_id: UUID, creator: str
) -> None:
    """Delete *creator*'s totals and state row when the custom group or setup just
    flushed is their only one, so the rebuild syncs their private families."""
    # FOR KEY SHARE waits out another save's uncommitted delete of these rows, so a
    # creator whose last group goes as their first setup lands counts 1 (#3247 review).
    # Review finding (#3247, no PostgreSQL race test for this lock) does not hold: Tests
    # rule 5 bars database tests; the test pins FOR KEY SHARE, and two connections
    # showed Postgres wait out an uncommitted delete, skip the row and let the drain's
    # non-key dirty mark through (PR body, round 3).
    counts = [
        sa.select(sa.func.count())
        .select_from(
            sa.select(table.created_by)
            .where(
                table.dataset_id == dataset_id,
                table.kind == "custom",
                table.created_by == creator,
            )
            .with_for_update(read=True, key_share=True)
            .subquery()
        )
        .scalar_subquery()
        for table in (LeaderboardGroup, LeaderboardModelSettings)
    ]
    # Review finding (STA-255 pre-push, two overlapping first saves both delete) does
    # not hold: each save asks its own dataset rebuild after its commit, which stores
    # the rows again; locking before the count would hold each custom save on drains.
    if await session.scalar(sa.select(counts[0] + counts[1])) != 1:
        return
    await lock_owners(session, [dataset_id])
    await session.execute(
        sa.delete(LeaderboardTaskTotals).where(
            LeaderboardTaskTotals.owner_kind == "dataset",
            LeaderboardTaskTotals.owner_id == dataset_id,
            LeaderboardTaskTotals.creator == creator,
        )
    )
    await session.execute(
        sa.delete(LeaderboardTotalsCreator).where(
            LeaderboardTotalsCreator.dataset_id == dataset_id,
            LeaderboardTotalsCreator.creator == creator,
        )
    )


async def _sync_unstored_creators(
    session: AsyncSession, creators: Collection[Owner]
) -> None:
    """Under the caller's dataset locks, replace each unstored creator's private totals
    whole and record their state rows."""
    wanted = sorted(
        {(owner_id, creator) for _, owner_id, creator in creators if creator}
    )
    if not wanted:
        return
    await session.execute(
        sa.delete(LeaderboardTaskTotals).where(
            LeaderboardTaskTotals.owner_kind == "dataset",
            in_arrays(
                (LeaderboardTaskTotals.owner_id, LeaderboardTaskTotals.creator),
                uuid_array(dataset_id for dataset_id, _ in wanted),
                text_array(creator for _, creator in wanted),
            ),
        )
    )
    private = await private_families(session, creators)
    for owner, families in sorted(private.items()):
        await store_owner_totals(session, owner, families)
    await _mark_creators_stored(session, creators)


async def _store_gap(session: AsyncSession, owner: Owner) -> bool:
    """Under the caller's owner lock, store *owner* whole if unstored, or replace an
    unstored creator's private totals; returns whether *owner* is now stored by it."""
    if not owner[2]:
        if await stored_owners(session, [owner]):
            return False
        return await store_owner_totals(session, owner, None)
    if await stored_creators(session, [owner]):
        return False
    await _sync_unstored_creators(session, [owner])
    return True


async def _sync_pending(
    sessions: async_sessionmaker[AsyncSession],
    pending: Iterable[Owner],
    caller: str,
    store: Callable[[AsyncSession, Owner], Awaitable[bool]] | None = None,
) -> tuple[int, Exception | None]:
    """Sync each of *pending* through *store* (`_store_gap` when None) under its owner
    lock, each in its own commit; returns the count written and the first failure."""
    done = 0
    failed: Exception | None = None
    for owner in pending:
        try:
            async with sessions() as session, session.begin():
                await lock_owners(session, [owner[1]])
                done += await (store or _store_gap)(session, owner)
        except Exception as exc:
            failed = failed or exc
            logger.warning(
                "leaderboard totals %s failed kind=%s owner=%s creator=%s "
                "type=%s error=%s",
                caller,
                *owner,
                type(exc).__name__,
                exc,
            )
    return done, failed


async def store_new_creators(
    sessions: async_sessionmaker[AsyncSession], dataset_id: UUID
) -> None:
    """Store each unstored creator's private families on the dataset, the dataset board
    rebuild's first step after a first custom group or setup."""
    async with sessions() as session:
        creators = await with_creators(session, [], [dataset_id])
        synced = await stored_creators(session, creators)
        pending = [owner for owner in creators if owner not in synced]
    _, failed = await _sync_pending(sessions, pending, "rebuild")
    if failed is not None:
        raise failed


async def _storable(session: AsyncSession, owners: Collection[Owner]) -> list[Owner]:
    """Those of the unstored *owners* with an attempt to store or older rows to replace.
    Any other keeps no row, so each start would read it whole again."""
    totals = LeaderboardTaskTotals
    found: set[tuple[str, UUID]] = set()
    # Review finding (local review, the check asks less than the full read) stands as
    # decided: an owner whose every attempt that read drops for a rarer reason is picked
    # at each start, as before, and the log's `owners` count then exceeds `stored`.
    for board in BOARD_OWNERS:
        ids = sorted(owner_id for kind, owner_id, _ in owners if kind == board.kind)
        if not ids:
            continue
        older = sa.select(totals.owner_id).where(
            totals.owner_kind == board.kind,
            totals.owner_id == sa.any_(uuid_array(ids)),
            totals.creator == "",
        )
        held = await session.scalars(older.union(board.attempted(ids)))
        found |= {(board.kind, owner_id) for owner_id in held}
    return [owner for owner in owners if owner[:2] in found]


async def backfill_task_totals(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Store whole each unstored board owner with an attempt, and sync each unstored
    creator's private families, each in its own commit under the drain's owner lock."""
    started = time.monotonic()
    # Review finding (#3118, catch a failed owner read) does not hold: `project_queued`
    # retries the pass's repairs when one raises, as for `backfill_stored_pages`'
    # unguarded owner read, and a caught failure would retry nothing.
    async with sessions() as session:
        held: set[tuple[str, UUID]] = set()
        for board in BOARD_OWNERS:
            for table in board.tables:
                column = getattr(table, board.owner_column)
                held |= {
                    (board.kind, owner_id)
                    for owner_id in await session.scalars(sa.select(column).distinct())
                }
        owners = await with_creators(session, held)
        own = [owner for owner in owners if not owner[2]]
        creators = [owner for owner in owners if owner[2]]
        stored = await stored_owners(session, own)
        synced = await stored_creators(session, creators)
        unstored = [owner for owner in own if owner not in stored]
        pending = await _storable(session, unstored)
        pending += [owner for owner in creators if owner not in synced]
    done, failed = await _sync_pending(sessions, pending, "backfill")
    logger.info(
        "leaderboard totals backfill owners=%d stored=%d ms=%d",
        len(pending),
        done,
        (time.monotonic() - started) * 1000,
    )
    # A failed owner fails the pass once the rest are stored, so `project_queued`
    # arms its retry, which stores only the owners still unstored.
    if failed is not None:
        raise failed
    return done
