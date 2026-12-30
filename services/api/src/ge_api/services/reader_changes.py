"""Each committed change that can move a custom benchmark's ordinary readers' answer,
routed as debt to every benchmark it can move and rebuilt by event (STA-878c)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeReaderPageGrant,
    CustomBenchmark,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    ReaderChangeAsk,
    ReaderChangeDebt,
    RunGroup,
    ScoreRefreshQueue,
)
from ge_api.services.analyze_rebuild import RebuildPass, request_rebuilds
from ge_api.services.analyze_stats import Family, _holdings, returned_relatives
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.benchmark_reader_totals import (
    ORDINARY_AUDIENCE,
    READER_WRITER_VERSION,
    covered,
    reader_states,
    store_reader_totals,
)
from ge_api.services.leaderboard_totals import WRITER_VERSION, family_key
from ge_api.services.lock_order import lock_owners
from ge_api.services.pass_timing import pass_count, pass_lap
from ge_api.services.reader_page_grants import lock_analyze_grants
from ge_api.services.worker_wakes import QUEUE_CHANNEL

logger = logging.getLogger(__name__)

#: The worker wake each ask's capture sends (`capture_reader_change_<source>`).
READER_CHANGE_SUBJECT = "queue:reader-changes"

# Keys of `changed c`: the rows a statement wrote, or an update's old and new row.
_GROUP_KEYS = (
    "SELECT NULL::uuid, c.group_id, NULL::text, NULL::text, NULL::text FROM changed c"
)
_BENCHMARK_KEYS = (
    "SELECT c.{column}, NULL::uuid, NULL::text, NULL::text, NULL::text FROM changed c"
)
_OWN_FAMILY_KEYS = (
    "SELECT NULL::uuid, NULL::uuid, c.task_org, c.task_name, NULL::text FROM changed c"
)
#: Per source: its events (I, U, D; every source also gets T), the columns an update
#: must change (`*` the whole row, `OF` also listed in `UPDATE OF`), and its rows'
#: keys as (benchmark_id, group_id, org, name, digest).
CAPTURE_SOURCES: tuple[tuple[str, str, str, str], ...] = (
    # Every score queue write, its dequeue and its failure: the family it names.
    (
        "score_refresh_queue",
        "IUD",
        "*",
        _OWN_FAMILY_KEYS,
    ),
    (
        "run_groups",
        "IUD",
        "group_id, custom_benchmark_id, owner_only",
        "SELECT c.custom_benchmark_id, c.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c",
    ),
    ("run_group_tasks", "IUD", "group_id, task_id, task_digest", _GROUP_KEYS),
    (
        "run_group_task_revisions",
        "IUD",
        "group_id, task_id, revision_digest",
        _GROUP_KEYS,
    ),
    ("run_group_jobs", "IUD", "group_id, task_id, job_id", _GROUP_KEYS),
    (
        "run_group_attempt_executions",
        "IUD",
        "slot_id, group_id, task_id, job_id, attempt_number, predecessor_job_id,"
        " replaces_trial_id",
        _GROUP_KEYS,
    ),
    ("run_group_attempt_slots", "IUD", "slot_id, group_id, task_id", _GROUP_KEYS),
    (
        "run_group_attempt_current_executions",
        "IUD",
        "slot_id, attempt_number, job_id",
        "SELECT NULL::uuid, s.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN run_group_attempt_slots s ON s.slot_id = c.slot_id",
    ),
    # A published benchmark's members are public in every benchmark (`public_member`).
    (
        "custom_benchmarks",
        "IUD",
        "benchmark_id, owner_id, visibility, archived_at, deletion_started_at,"
        " leaderboard_task_ids, leaderboard_source_group_id,"
        " leaderboard_ignore_task_versions",
        "SELECT c.benchmark_id, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " LEFT JOIN custom_benchmark_tasks m ON m.benchmark_id = c.benchmark_id"
        " LEFT JOIN tasks t ON t.task_id = m.task_id",
    ),
    (
        "custom_benchmark_tasks",
        "IUD",
        "benchmark_id, ordinal, task_id, task_digest",
        "SELECT c.benchmark_id, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " LEFT JOIN tasks t ON t.task_id = c.task_id",
    ),
    # One member's approval mark hides its group (`unapproved_group`), so this row also
    # asks by the task's groups. The score queue watches readers' other task columns.
    (
        "tasks",
        "U",
        "task_id, digest, generated_origin",
        "SELECT NULL::uuid, NULL::uuid, c.org, c.name, NULL::text FROM changed c"
        " UNION ALL SELECT NULL::uuid, m.group_id, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN run_group_tasks m ON m.task_id = c.task_id",
    ),
    (
        "task_run_returns",
        "U",
        "fork_task_id, parent_task_id, parent_version, fork_digest",
        "SELECT NULL::uuid, NULL::uuid, c.parent_org, c.parent_name, NULL::text"
        " FROM changed c UNION ALL"
        " SELECT NULL::uuid, NULL::uuid, t.org, t.name, NULL::text FROM changed c"
        " JOIN tasks t ON t.task_id = c.fork_task_id",
    ),
    # The projector's rewrites dequeue a score row; this catches backfills. UPDATE OF
    # is safe: no BEFORE trigger sets a compared column here (ADR-0056 decision 9).
    (
        "trial_outcomes",
        "U",
        "OF trial_id, job_id, task_id, task_org, task_name, task_version, task_digest,"
        " root_trial_id, authoritative, eligible, outcome_class, no_answer,"
        " score_reward, display_reward, evaluation_config_digest, contributor_user_id,"
        " order_started_at, root_agent_job_id, root_finished_at, finished_at, cost_usd,"
        " runtime_seconds, is_imported, attempt_count, retained_total_trajectories,"
        " retained_observed_trajectories, retained_estimated_trajectories,"
        " retained_estimated_cost_usd, retained_known_prompt_tokens,"
        " retained_prompt_tokens_covered_trajectories, retained_known_cached_tokens,"
        " retained_cached_tokens_covered_trajectories,"
        " retained_known_completion_tokens,"
        " retained_completion_tokens_covered_trajectories, retained_known_cost_usd,"
        " retained_cost_usd_covered_trajectories, ungraded, usage,"
        " retained_pricing_basis, retained_recorded_cost_scope,"
        " retained_missing_trajectory_inventory, solved, failure_class, refusal",
        _OWN_FAMILY_KEYS,
    ),
    (
        "job_outcomes",
        "U",
        "job_id, task_org, task_name, eligible, best_display_reward, trial_count,"
        " graded_count, solved",
        _OWN_FAMILY_KEYS,
    ),
    # Page inputs of one benchmark: its retained membership and saved definitions.
    (
        "benchmark_membership_snapshots",
        "IUD",
        "benchmark_id, digest, members, comparison_source_group_ids,"
        " independent_comparison",
        _BENCHMARK_KEYS.format(column="benchmark_id"),
    ),
    (
        "leaderboard_groups",
        "IUD",
        "custom_benchmark_id, group_id, kind, position, definition",
        _BENCHMARK_KEYS.format(column="custom_benchmark_id"),
    ),
    (
        "leaderboard_model_settings",
        "IUD",
        "custom_benchmark_id, kind, definition",
        _BENCHMARK_KEYS.format(column="custom_benchmark_id"),
    ),
    (
        "leaderboard_model_groups",
        "IUD",
        "settings_id, group_id, position, definition",
        "SELECT s.custom_benchmark_id, NULL::uuid, NULL::text, NULL::text, NULL::text"
        " FROM changed c JOIN leaderboard_model_settings s ON s.id = c.settings_id",
    ),
    (
        "configuration_observed_efforts",
        "IU",
        "config_digest, efforts",
        "SELECT NULL::uuid, NULL::uuid, NULL::text, NULL::text, c.config_digest"
        " FROM changed c",
    ),
)


def _capture_function(table: str, keys: str) -> str:
    """The source's capture: a truncate asks for everything; an update's row or an
    insert's or delete's rows ask by their keys, and an empty statement returns."""
    ask = f"""keyed(benchmark_id, group_id, org, name, digest) AS MATERIALIZED ({keys}),
        families AS (SELECT DISTINCT org, name FROM keyed WHERE org IS NOT NULL)
        INSERT INTO reader_change_asks
            (source, benchmark_ids, group_ids, family_orgs, family_names, digests)
        SELECT TG_TABLE_NAME,
            ARRAY(SELECT DISTINCT benchmark_id FROM keyed
                WHERE benchmark_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT DISTINCT group_id FROM keyed
                WHERE group_id IS NOT NULL ORDER BY 1),
            ARRAY(SELECT org FROM families ORDER BY org, name),
            ARRAY(SELECT name FROM families ORDER BY org, name),
            ARRAY(SELECT DISTINCT digest FROM keyed WHERE digest IS NOT NULL ORDER BY 1)
        WHERE EXISTS (SELECT 1 FROM keyed WHERE benchmark_id IS NOT NULL
            OR group_id IS NOT NULL OR org IS NOT NULL OR digest IS NOT NULL)"""
    return f"""CREATE FUNCTION capture_reader_change_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        INSERT INTO reader_change_asks (source, everything)
            VALUES (TG_TABLE_NAME, true);
    ELSIF TG_OP = 'UPDATE' THEN
        WITH changed AS (SELECT OLD.* UNION ALL SELECT NEW.*),
        {ask};
    ELSIF EXISTS (SELECT FROM reader_rows) THEN
        WITH changed AS (SELECT * FROM reader_rows),
        {ask};
    END IF;
    IF FOUND THEN
        PERFORM pg_notify('{QUEUE_CHANNEL}', '{READER_CHANGE_SUBJECT}');
    END IF;
    RETURN NULL;
END;
$$"""


def _capture_triggers(table: str, events: str, columns: str) -> list[str]:
    """The source's triggers: an update per row whose *columns* (or whole row) moved,
    an insert or a delete per statement over its rows, and a truncate."""
    run = f"EXECUTE FUNCTION capture_reader_change_{table}()"
    listed = [name.strip() for name in columns.removeprefix("OF ").split(",")]
    old = ", ".join(f"OLD.{name}" for name in listed)
    new = ", ".join(f"NEW.{name}" for name in listed)
    moved = (
        "OLD IS DISTINCT FROM NEW"
        if columns == "*"
        else f"({old}) IS DISTINCT FROM ({new})"
    )
    update = f"UPDATE OF {', '.join(listed)}" if columns.startswith("OF ") else "UPDATE"
    made = []
    for event, verb, rows in (
        ("I", "INSERT", "REFERENCING NEW TABLE AS reader_rows FOR EACH STATEMENT"),
        ("U", update, f"FOR EACH ROW WHEN ({moved})"),
        ("D", "DELETE", "REFERENCING OLD TABLE AS reader_rows FOR EACH STATEMENT"),
    ):
        if event in events:
            made.append(
                f"CREATE TRIGGER reader_change_{table}_{verb.split()[0].lower()}"
                f" AFTER {verb} ON {table}\n    {rows}\n    {run}"
            )
    made.append(
        f"CREATE TRIGGER reader_change_{table}_truncate AFTER TRUNCATE ON {table}\n"
        f"    FOR EACH STATEMENT {run}"
    )
    return made


def capture_sql() -> tuple[str, ...]:
    """Every statement that installs the capture: each source's function, then its
    triggers."""
    return tuple(
        statement
        for table, events, columns, keys in CAPTURE_SOURCES
        for statement in (
            _capture_function(table, keys),
            *_capture_triggers(table, events, columns),
        )
    )


#: An ask as the router reads it, in this column order.
ASK_COLUMNS = (
    ReaderChangeAsk.ask_id,
    ReaderChangeAsk.benchmark_ids,
    ReaderChangeAsk.group_ids,
    ReaderChangeAsk.family_orgs,
    ReaderChangeAsk.family_names,
    ReaderChangeAsk.digests,
    ReaderChangeAsk.everything,
)

#: Each benchmark an ask reaches, with the families to rebuild; None rebuilds it whole.
Routed = dict[UUID, set[Family] | None]


def _families(orgs: Sequence[str] | None, names: Sequence[str] | None) -> set[Family]:
    """The (org, name) families of two parallel arrays."""
    return set(zip(orgs or (), names or (), strict=True))


def _reach(
    routed: Routed, benchmarks: Iterable[UUID], families: set[Family] | None
) -> None:
    """Add *benchmarks* to *routed*: whole wins over narrowed; narrowed sets join."""
    for benchmark_id in benchmarks:
        held = routed.get(benchmark_id, set())
        if held is None or families is None:
            routed[benchmark_id] = None
        else:
            routed[benchmark_id] = held | families


async def route_asks(session: AsyncSession, asks: Sequence[Any]) -> dict[int, Routed]:
    """Each ask's benchmarks, from current state and each stored answer's dependencies,
    so a change whose old side no longer joins still reaches the answer that read it."""
    groups = sorted({g for ask in asks for g in ask[2] or ()})
    changed = {f for ask in asks for f in _families(ask[3], ask[4])}
    related = await returned_relatives(session, changed)
    counted = changed | {f for found in related.values() for f in found}
    keys = {family_key(*family): family for family in counted}
    group_owners: dict[UUID, set[UUID]] = {}
    if groups:
        current = sa.select(RunGroup.group_id, RunGroup.custom_benchmark_id).where(
            RunGroup.group_id == sa.any_(uuid_array(groups)),
            RunGroup.custom_benchmark_id.is_not(None),
        )
        for group_id, benchmark_id in await session.execute(current):
            group_owners.setdefault(group_id, set()).add(benchmark_id)
    family_holders: dict[Family, set[UUID]] = {}
    for benchmark_id, held in (await _holdings(session, counted)).items():
        for family in held:
            family_holders.setdefault(family, set()).add(benchmark_id)
    if groups or keys:
        manifest = LeaderboardTotalsAudience
        stored = sa.select(
            manifest.benchmark_id, manifest.group_ids, manifest.held_families
        ).where(
            manifest.audience == ORDINARY_AUDIENCE,
            sa.or_(
                manifest.group_ids.overlap(uuid_array(groups)),
                manifest.held_families.overlap(text_array(sorted(keys))),
            ),
        )
        for benchmark_id, read_groups, held_keys in await session.execute(stored):
            for group_id in set(read_groups or ()) & set(groups):
                group_owners.setdefault(group_id, set()).add(benchmark_id)
            for key in set(held_keys or ()) & keys.keys():
                family_holders.setdefault(keys[key], set()).add(benchmark_id)
    digests = sorted({d for ask in asks for d in ask[5] or ()})
    digest_holders: dict[str, set[UUID]] = {}
    if digests:
        totals = LeaderboardTaskTotals
        holding = (
            sa.select(totals.config_digest, totals.owner_id)
            .distinct()
            .where(
                totals.owner_kind == "benchmark",
                totals.config_digest == sa.any_(text_array(digests)),
            )
        )
        for digest, benchmark_id in await session.execute(holding):
            digest_holders.setdefault(digest, set()).add(benchmark_id)
    every: set[UUID] = set()
    if any(ask[6] for ask in asks):
        every = set(
            await session.scalars(
                sa.union(
                    sa.select(CustomBenchmark.benchmark_id),
                    sa.select(LeaderboardTotalsAudience.benchmark_id),
                )
            )
        )
    routed: dict[int, Routed] = {}
    for ask_id, benchmarks, ask_groups, orgs, names, ask_digests, everything in asks:
        reached: Routed = {}
        whole = set(benchmarks or ())
        whole |= {b for g in ask_groups or () for b in group_owners.get(g, ())}
        whole |= {b for d in ask_digests or () for b in digest_holders.get(d, ())}
        _reach(reached, every if everything else whole, None)
        for family in _families(orgs, names):
            counts = {family, *related.get(family, ())}
            for under in counts:
                _reach(reached, family_holders.get(under, ()), counts)
        routed[ask_id] = reached
    return routed


async def drain_reader_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Route every visible ask to debt and delete exactly the asks read, in one commit
    that also asks each debtor's rebuild; returns whether any was found."""
    async with factory() as session, session.begin():
        read = sa.select(*ASK_COLUMNS).order_by(ReaderChangeAsk.ask_id)
        asks = (await session.execute(read.with_for_update())).all()
        if not asks:
            return False, False
        routed = await route_asks(session, asks)
        debtor_ids = {
            benchmark_id for reached in routed.values() for benchmark_id in reached
        }
        debts = [
            {
                "benchmark_id": benchmark_id,
                "ask_id": ask_id,
                "family_orgs": None if held is None else [o for o, _ in sorted(held)],
                "family_names": None if held is None else [n for _, n in sorted(held)],
            }
            for ask_id, reached in sorted(routed.items())
            for benchmark_id, held in sorted(reached.items())
        ]
        if debts:
            await lock_analyze_grants(session)
            await session.execute(
                pg_insert(ReaderChangeDebt).on_conflict_do_nothing(), debts
            )
            grant = AnalyzeReaderPageGrant
            await session.execute(
                sa.update(grant)
                .where(
                    grant.benchmark_id == sa.any_(uuid_array(debtor_ids)),
                    ~grant.updating,
                )
                .values(updating=True)
            )
        served = sa.literal([ask[0] for ask in asks], sa.ARRAY(sa.BigInteger))
        await session.execute(
            sa.delete(ReaderChangeAsk).where(ReaderChangeAsk.ask_id == sa.any_(served))
        )
        request_rebuilds(
            session, {("benchmark", b) for b in debtor_ids}, cause="reader change"
        )
    logger.info(
        "reader change asks routed asks=%d debts=%d benchmarks=%d",
        len(asks),
        len(debts),
        len(debtor_ids),
    )
    return True, False


async def _narrowed(
    session: AsyncSession, benchmark_id: UUID, owed: Sequence[Any]
) -> set[Family] | None:
    """The families every observed debt names, when the stored answer is covered so
    only they can have moved; otherwise None, a whole rebuild."""
    if any(orgs is None for _, orgs, _ in owed):
        return None
    if not covered((await reader_states(session, [benchmark_id]))[benchmark_id]):
        return None
    return {family for _, orgs, names in owed for family in _families(orgs, names)}


async def store_reader_debt(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Rebuild the benchmark's ordinary readers' answer for the debt it owes now, under
    its owner lock, and delete exactly that debt in the same commit."""
    debt = ReaderChangeDebt
    try:
        async with sessions() as session, session.begin():
            with pass_lap("reader_lock"):
                await lock_owners(session, [benchmark_id])
            owed = (
                await session.execute(
                    sa.select(debt.ask_id, debt.family_orgs, debt.family_names).where(
                        debt.benchmark_id == benchmark_id
                    )
                )
            ).all()
            if owed:
                families = await _narrowed(session, benchmark_id, owed)
                pass_count("reader_whole", int(families is None))
                pass_count("reader_families", len(families or ()))
                # A gone benchmark's rows and manifest are deleted, never built again.
                await store_reader_totals(session, benchmark_id, families)
                observed = sa.literal(
                    sorted(row[0] for row in owed), sa.ARRAY(sa.BigInteger)
                )
                with pass_lap("reader_writes"):
                    await session.execute(
                        sa.delete(debt).where(
                            debt.benchmark_id == benchmark_id,
                            debt.ask_id == sa.any_(observed),
                        )
                    )
        pass_count("reader_committed")
    except Exception as exc:
        # The debt stays; the workflow's failed pass retries it.
        logger.warning(
            "reader change debt failed benchmark=%s type=%s error=%s",
            benchmark_id,
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()


def owed_benchmarks() -> sa.Select[tuple[UUID]]:
    """Every benchmark holding debt, which a start pass asks to rebuild."""
    return sa.select(ReaderChangeDebt.benchmark_id).distinct()


def reader_fresh(benchmark_id: Any) -> sa.ColumnElement[bool]:
    """Whether the benchmark's stored ordinary answer is current, in the reading
    statement's snapshot: covered, owing nothing, and no change waits to reach it."""
    # Review finding shown invalid ("never run on PostgreSQL"): the STA-878c scratch run
    # made each clause false alone, with controls, on PostgreSQL 18 (ADR-0056); it found
    # the count's lost correlation, which the compile test now pins.
    manifest = aliased(LeaderboardTotalsAudience, name="fresh_manifest")
    owner = aliased(LeaderboardTotalsAudience, name="fresh_owner")
    totals = aliased(LeaderboardTaskTotals, name="fresh_totals")
    held = aliased(LeaderboardTaskTotals, name="fresh_digest")
    ask = aliased(ReaderChangeAsk, name="fresh_ask")
    generation = sa.func.coalesce(
        sa.select(owner.generation)
        .where(owner.benchmark_id == manifest.benchmark_id, owner.audience == "")
        .scalar_subquery(),
        0,
    )
    replaced = sa.func.unnest(manifest.replaced_keys, manifest.replaced_rows)
    expected = replaced.table_valued("key", "rows").render_derived("fresh_expected")
    reader_rows = sa.and_(
        totals.owner_kind == "benchmark",
        totals.owner_id == manifest.benchmark_id,
        totals.creator == ORDINARY_AUDIENCE,
    )
    # Correlate to the outer manifest so reader rows are counted once per check.
    actual = (
        sa.select(
            totals.task_key.label("key"),
            sa.func.count().label("actual_rows"),
        )
        .where(reader_rows)
        .group_by(totals.task_key)
        .correlate(manifest)
        .subquery("fresh_actual")
    )
    mismatch = (
        sa.exists()
        .select_from(actual.join(expected, expected.c.key == actual.c.key, full=True))
        .where(
            sa.or_(
                sa.and_(
                    expected.c.rows > 0,
                    sa.func.coalesce(actual.c.actual_rows, 0) != expected.c.rows,
                ),
                sa.and_(
                    actual.c.actual_rows.is_not(None),
                    sa.func.coalesce(expected.c.rows, 0) == 0,
                ),
            )
        )
    )
    pairs = (
        sa.func.unnest(ask.family_orgs, ask.family_names)
        .table_valued("org", "name")
        .render_derived("fresh_pairs")
    )
    joined = sa.func.array_agg(pairs.c.org.concat("/").concat(pairs.c.name))
    ask_keys = sa.type_coerce(sa.select(joined).scalar_subquery(), ARRAY(sa.Text))
    queued_key = ScoreRefreshQueue.task_org.concat("/").concat(
        ScoreRefreshQueue.task_name
    )
    return (
        sa.select(1)
        .where(
            manifest.benchmark_id == benchmark_id,
            manifest.audience == ORDINARY_AUDIENCE,
            manifest.writer_version >= READER_WRITER_VERSION,
            manifest.group_ids.is_not(None),
            manifest.base_generation == generation,
            sa.func.cardinality(manifest.replaced_keys)
            == sa.func.cardinality(manifest.replaced_rows),
            ~sa.exists().where(
                totals.owner_kind == "benchmark",
                totals.owner_id == manifest.benchmark_id,
                totals.creator == "",
                totals.writer_version < WRITER_VERSION,
            ),
            ~mismatch,
            ~sa.exists().where(ReaderChangeDebt.benchmark_id == manifest.benchmark_id),
            ~sa.exists().where(
                sa.or_(
                    ask.everything,
                    manifest.benchmark_id == sa.any_(ask.benchmark_ids),
                    ask.group_ids.overlap(manifest.group_ids),
                    ask_keys.overlap(manifest.held_families),
                    # As `route_asks` routes it: a digest this benchmark's totals hold.
                    sa.exists()
                    .where(
                        held.owner_kind == "benchmark",
                        held.owner_id == manifest.benchmark_id,
                        held.config_digest == sa.any_(ask.digests),
                    )
                    .correlate(manifest, ask),
                )
            ),
            ~sa.exists().where(queued_key == sa.any_(manifest.held_families)),
        )
        .exists()
    )


async def _nothing_stale() -> None:
    """Write no asks at worker start: each outstanding ask and debt is already a row."""


async def reader_change_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Route each reader change ask as it commits (`serve_asks`), with no gap after."""

    async def drain() -> tuple[bool, bool]:
        """One pass over the asks waiting now."""
        return await drain_reader_asks(factory)

    queue = AskQueue("reader change ask", READER_CHANGE_SUBJECT, _nothing_stale, drain)
    await serve_asks(queue, stop)
