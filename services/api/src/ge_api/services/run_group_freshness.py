"""Per-run-group freshness counters, stored coverage and reader checks.
Tracks additions to qualifying outcomes per run group for stored rounds headers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, array
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CustomBenchmark,
    RunGroup,
    RunGroupRevision,
    RunGroupRevisionPending,
    StoredBenchmarkRounds,
    TrialOutcome,
)
from ge_api.services.leaderboard_groups import visible_run_scope
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES, group_job_membership
from ge_core.ports.identity import Principal

_OLD_ROWS = "rgr_old_rows"
_NEW_ROWS = "rgr_new_rows"
_QUALIFYING_PREDICATE = "root_agent_job_id IS NOT NULL AND (eligible OR ungraded)"


@dataclass(frozen=True, slots=True)
class FreshnessSource:
    """One watched table whose added pairs queue run groups for pass-3 settlement."""

    table: str
    function_name: str
    insert_trigger: str
    update_trigger: str
    projected_columns: tuple[str, ...]
    where_clause: str | None
    group_lookup_sql: str
    extra_ctes_sql: str = ""


def _membership_union_sql(root_cte: str) -> str:
    """Resolve distinct `group_id` values for added `root_agent_job_id`s across all
    `MEMBERSHIP_TABLES` arms."""
    arms = " UNION ".join(
        f"SELECT m.group_id FROM {table.__tablename__} m"
        f" JOIN {root_cte} a ON m.job_id = a.root_agent_job_id"
        for table in MEMBERSHIP_TABLES
    )
    return arms


def _build_freshness_sources() -> tuple[FreshnessSource, ...]:
    """Derive the freshness registry from `trial_outcomes` and `MEMBERSHIP_TABLES`."""
    sources: list[FreshnessSource] = [
        FreshnessSource(
            table=TrialOutcome.__tablename__,
            function_name=f"run_group_revision_{TrialOutcome.__tablename__}",
            insert_trigger=f"rgr_{TrialOutcome.__tablename__}_insert",
            update_trigger=f"rgr_{TrialOutcome.__tablename__}_update",
            projected_columns=("root_agent_job_id", "trial_id"),
            where_clause=_QUALIFYING_PREDICATE,
            group_lookup_sql=_membership_union_sql("added_roots"),
            extra_ctes_sql=(
                " added_roots AS (SELECT DISTINCT root_agent_job_id FROM added),"
            ),
        )
    ]
    for table in MEMBERSHIP_TABLES:
        name = table.__tablename__
        sources.append(
            FreshnessSource(
                table=name,
                function_name=f"run_group_revision_{name}",
                insert_trigger=f"rgr_{name}_insert",
                update_trigger=f"rgr_{name}_update",
                projected_columns=("group_id", "job_id"),
                where_clause=None,
                group_lookup_sql="SELECT DISTINCT group_id FROM added",
            )
        )
    return tuple(sources)


#: Single registry of tables and pair projections that bump `run_group_revisions`.
FRESHNESS_SOURCES: tuple[FreshnessSource, ...] = _build_freshness_sources()


@dataclass(frozen=True, slots=True)
class RoundsCoverageCapture:
    """Aligned run-group revision snapshot and sparse omissions for one header."""

    group_ids: list[UUID]
    group_revisions: list[int]
    omissions: dict[str, list[str]]


def _source_trigger_function_sql(source: FreshnessSource) -> str:
    """Build the trigger function queueing pending groups and a stage-1 marker."""
    cols = ", ".join(source.projected_columns)
    where = f" WHERE {source.where_clause}" if source.where_clause else ""
    insert_added = f"SELECT DISTINCT {cols} FROM {_NEW_ROWS}{where}"
    update_added = (
        f"SELECT {cols} FROM {_NEW_ROWS}{where}"
        f" EXCEPT SELECT {cols} FROM {_OLD_ROWS}{where}"
    )

    def _enqueue(added_sql: str) -> str:
        """Queue distinct affected groups and a single pass-1 marker when nonempty."""
        return (
            f"WITH added AS ({added_sql}),"
            f"{source.extra_ctes_sql}"
            f" groups AS ({source.group_lookup_sql}),"
            " queued AS ("
            "INSERT INTO run_group_revision_pending (txid, group_id)"
            " SELECT pg_current_xact_id(), group_id FROM groups"
            " ON CONFLICT DO NOTHING RETURNING group_id)"
            " INSERT INTO run_group_revision_markers (txid, stage)"
            " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
            " ON CONFLICT DO NOTHING;"
        )

    return (
        f"CREATE OR REPLACE FUNCTION {source.function_name}() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        f"    IF NOT EXISTS (SELECT 1 FROM {_NEW_ROWS}) THEN\n"
        "        RETURN NULL;\n"
        "    END IF;\n"
        "    IF TG_OP = 'INSERT' THEN\n"
        f"        {_enqueue(insert_added)}\n"
        "    ELSE\n"
        f"        {_enqueue(update_added)}\n"
        "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$"
    )


#: Pass-3 marker hopper and single ascending-UUID settlement function (ADR-0054).
SETTLE_RUN_GROUP_REVISIONS_FN = (
    "CREATE OR REPLACE FUNCTION settle_run_group_revisions() RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    DELETE FROM run_group_revision_markers\n"
    "    WHERE txid = NEW.txid AND stage = NEW.stage;\n"
    "    IF NOT FOUND THEN\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    IF NEW.stage < 3 THEN\n"
    "        INSERT INTO run_group_revision_markers (txid, stage)\n"
    "        VALUES (NEW.txid, NEW.stage + 1)\n"
    "        ON CONFLICT DO NOTHING;\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    WITH drained AS (\n"
    "        DELETE FROM run_group_revision_pending\n"
    "        WHERE txid = NEW.txid\n"
    "        RETURNING group_id\n"
    "    )\n"
    "    INSERT INTO run_group_revisions (group_id, revision)\n"
    "    SELECT group_id, 1\n"
    "    FROM drained\n"
    "    ORDER BY group_id\n"
    "    ON CONFLICT (group_id) DO UPDATE\n"
    "    SET revision = run_group_revisions.revision + 1;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$"
)

SETTLE_MARKER_TRIGGER = (
    "CREATE CONSTRAINT TRIGGER run_group_revision_marker_step"
    " AFTER INSERT ON run_group_revision_markers"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
    " EXECUTE FUNCTION settle_run_group_revisions()"
)


def freshness_sql() -> tuple[str, ...]:
    """Every function, `SET jit = off`, and trigger DDL statement for STA-868A."""
    statements: list[str] = [
        SETTLE_RUN_GROUP_REVISIONS_FN,
        "ALTER FUNCTION settle_run_group_revisions() SET jit = off",
        SETTLE_MARKER_TRIGGER,
    ]
    for source in FRESHNESS_SOURCES:
        statements.append(_source_trigger_function_sql(source))
        statements.append(f"ALTER FUNCTION {source.function_name}() SET jit = off")
        statements.append(
            f"CREATE TRIGGER {source.insert_trigger} AFTER INSERT ON {source.table}\n"
            f"    REFERENCING NEW TABLE AS {_NEW_ROWS}\n"
            f"    FOR EACH STATEMENT EXECUTE FUNCTION {source.function_name}()"
        )
        statements.append(
            f"CREATE TRIGGER {source.update_trigger} AFTER UPDATE ON {source.table}\n"
            f"    REFERENCING OLD TABLE AS {_OLD_ROWS} NEW TABLE AS {_NEW_ROWS}\n"
            f"    FOR EACH STATEMENT EXECUTE FUNCTION {source.function_name}()"
        )
    return tuple(statements)


def freshness_downgrade_sql() -> tuple[str, ...]:
    """Exact inverse DDL dropping every trigger and function of `freshness_sql`."""
    statements: list[str] = []
    for source in reversed(FRESHNESS_SOURCES):
        statements.append(
            f"DROP TRIGGER IF EXISTS {source.update_trigger} ON {source.table}"
        )
        statements.append(
            f"DROP TRIGGER IF EXISTS {source.insert_trigger} ON {source.table}"
        )
        statements.append(f"DROP FUNCTION IF EXISTS {source.function_name}()")
    statements.append(
        "DROP TRIGGER IF EXISTS run_group_revision_marker_step"
        " ON run_group_revision_markers"
    )
    statements.append("DROP FUNCTION IF EXISTS settle_run_group_revisions()")
    return tuple(statements)


def rounds_coverage_statement(
    benchmark_id: UUID, page_trial_ids: Iterable[UUID]
) -> sa.Select[Any]:
    """Single-statement read of every benchmark group's revision and unfiltered
    qualifying trial IDs outside *page_trial_ids* across all `MEMBERSHIP_TABLES`."""
    bench_groups = (
        sa.select(RunGroup.group_id)
        .where(RunGroup.custom_benchmark_id == benchmark_id)
        .cte("bench_groups")
    )
    links = sa.union(
        *(
            sa.select(table.group_id, table.job_id).where(
                table.group_id.in_(sa.select(bench_groups.c.group_id))
            )
            for table in MEMBERSHIP_TABLES
        )
    ).cte("bench_group_links")
    held = uuid_array(page_trial_ids)
    qualifying_omissions = (
        sa.select(links.c.group_id, TrialOutcome.trial_id)
        .select_from(links)
        .join(
            TrialOutcome,
            sa.and_(
                TrialOutcome.root_agent_job_id == links.c.job_id,
                sa.or_(
                    TrialOutcome.eligible.is_(True), TrialOutcome.ungraded.is_(True)
                ),
                TrialOutcome.trial_id != sa.all_(held),
            ),
        )
        .cte("bench_omissions")
    )
    omission_ids = sa.func.coalesce(
        sa.cast(
            sa.func.array_agg(sa.distinct(qualifying_omissions.c.trial_id)).filter(
                qualifying_omissions.c.trial_id.is_not(None)
            ),
            ARRAY(sa.Uuid),
        ),
        sa.literal([], ARRAY(sa.Uuid)),
    ).label("omission_trial_ids")
    return (
        sa.select(
            bench_groups.c.group_id.label("group_id"),
            sa.func.coalesce(RunGroupRevision.revision, 0).label("revision"),
            omission_ids,
        )
        .select_from(bench_groups)
        .outerjoin(
            RunGroupRevision,
            RunGroupRevision.group_id == bench_groups.c.group_id,
        )
        .outerjoin(
            qualifying_omissions,
            qualifying_omissions.c.group_id == bench_groups.c.group_id,
        )
        .group_by(bench_groups.c.group_id, RunGroupRevision.revision)
        .order_by(bench_groups.c.group_id)
    )


def build_rounds_coverage(
    rows: Iterable[Mapping[Any, Any]], page_trial_ids: Iterable[UUID]
) -> RoundsCoverageCapture:
    """Canonicalize captured group revisions and sparse omissions ordered by UUID."""
    held = set(page_trial_ids)
    by_group: dict[UUID, tuple[int, list[UUID]]] = {}
    for row in rows:
        raw_group = row["group_id"]
        group_id = raw_group if isinstance(raw_group, UUID) else UUID(str(raw_group))
        revision = int(row["revision"] or 0)
        raw_omissions = row["omission_trial_ids"] or ()
        omitted = sorted(
            {
                tid
                for item in raw_omissions
                if (tid := (item if isinstance(item, UUID) else UUID(str(item))))
                not in held
            },
            key=str,
        )
        by_group[group_id] = (revision, omitted)
    ordered_groups = sorted(by_group, key=str)
    group_revisions = [by_group[group_id][0] for group_id in ordered_groups]
    omissions = {
        str(group_id): [str(trial_id) for trial_id in by_group[group_id][1]]
        for group_id in ordered_groups
        if by_group[group_id][1]
    }
    return RoundsCoverageCapture(
        group_ids=ordered_groups,
        group_revisions=group_revisions,
        omissions=omissions,
    )


async def capture_rounds_coverage(
    session: AsyncSession, benchmark_id: UUID, page_trial_ids: Iterable[UUID]
) -> RoundsCoverageCapture:
    """Capture aligned group revisions and sparse omissions in one SQL statement."""
    held = list(page_trial_ids)
    rows = (
        (await session.execute(rounds_coverage_statement(benchmark_id, held)))
        .mappings()
        .all()
    )
    return build_rounds_coverage(rows, held)


def _coverage_comparison(
    benchmark: CustomBenchmark,
    generation: int,
    principal: Principal,
    group_id: UUID | None,
) -> sa.Select[Any]:
    """Compare visible revisions including this transaction's pending writes."""
    header = StoredBenchmarkRounds
    proof = (
        sa.select(
            header.coverage_group_ids.label("groups"),
            header.coverage_group_revisions.label("revisions"),
            header.coverage_omissions.label("omissions"),
        )
        .where(
            header.benchmark_id == benchmark.benchmark_id,
            header.generation == generation,
        )
        .cte("held_proof")
    )
    groups, revisions, omissions = proof.c
    captured = sa.select(
        sa.func.unnest(groups).label("group_id"),
        sa.func.unnest(revisions).label("revision"),
    ).cte("captured_groups")
    invalid = (
        sa.select(captured.c.group_id)
        .group_by(captured.c.group_id)
        .having(
            sa.or_(
                captured.c.group_id.is_(None),
                sa.func.count() != 1,
                sa.func.count(captured.c.revision) != 1,
                sa.func.min(captured.c.revision) < 0,
            )
        )
        .exists()
    )
    # Never expand a non-object or cast an untrusted key to uuid.
    is_object = sa.func.jsonb_typeof(omissions) == "object"
    entries = sa.func.jsonb_each(sa.case((is_object, omissions))).table_valued(
        sa.column("key", sa.Text), sa.column("value", JSONB)
    )
    items = (
        sa.select(entries.c.key, entries.c.value, captured.c.group_id)
        .select_from(proof)
        .join(entries, sa.true())
        .outerjoin(captured, sa.cast(captured.c.group_id, sa.Text) == entries.c.key)
        .cte("omitted_trials")
    )
    valid = sa.and_(
        groups.is_not(None),
        revisions.is_not(None),
        sa.func.coalesce(sa.func.array_ndims(groups), 0) <= 1,
        sa.func.coalesce(sa.func.array_ndims(revisions), 0) <= 1,
        ~invalid,
        is_object,
        ~sa.exists().where(
            sa.or_(
                items.c.group_id.is_(None),
                sa.func.jsonb_typeof(items.c.value) != "array",
            )
        ),
    )

    pending = RunGroupRevisionPending
    dirty = sa.or_(
        captured.c.group_id.is_(None),
        captured.c.revision != sa.func.coalesce(RunGroupRevision.revision, 0),
        pending.group_id.is_not(None),
    )
    visible = (
        sa.select(RunGroup.group_id, dirty.label("dirty"))
        .select_from(RunGroup)
        .outerjoin(captured, captured.c.group_id == RunGroup.group_id)
        .outerjoin(RunGroupRevision, RunGroupRevision.group_id == RunGroup.group_id)
        .outerjoin(
            pending,
            sa.and_(
                pending.group_id == RunGroup.group_id,
                pending.txid == sa.func.pg_current_xact_id_if_assigned(),
            ),
        )
        .where(*visible_run_scope(benchmark, principal))
    )
    if group_id is not None:
        visible = visible.where(RunGroup.group_id == group_id)
    compared = visible.cte("compared_groups")
    changed = (
        sa.select(sa.func.array_agg(compared.c.group_id))
        .where(compared.c.dirty)
        .scalar_subquery()
    )
    clean_omissions = (
        sa.select(sa.func.jsonb_object_agg(items.c.key, items.c.value))
        .join(compared, compared.c.group_id == items.c.group_id)
        .where(~compared.c.dirty)
        .scalar_subquery()
    )
    return sa.select(
        valid.label("valid"),
        sa.func.coalesce(changed, array([], type_=sa.Uuid)).label("dirty_ids"),
        sa.func.coalesce(clean_omissions, sa.literal({}, JSONB)).label("omissions"),
    ).select_from(proof)


def _omitted_ids(omissions: dict[str, Any]) -> set[UUID] | None:
    """Decode sparse omission lists, leaving malformed proof data for the exact read."""
    ids: set[UUID] = set()
    for values in omissions.values():
        if not isinstance(values, list) or not values:
            return None
        for value in values:
            if not isinstance(value, str):
                return None
            try:
                ids.add(UUID(value))
            except ValueError:
                return None
    return ids


async def rounds_candidates(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    generation: int,
    page_trial_ids: tuple[UUID, ...],
    principal: Principal,
    group_id: UUID | None,
    *,
    repeatable: bool,
) -> list[UUID] | None:
    """Return candidates, [] for proven coverage or None for a full check."""
    comparison = _coverage_comparison(benchmark, generation, principal, group_id)
    row = (await session.execute(comparison)).one_or_none()
    if row is None or not row.valid:
        return None
    if not row.dirty_ids and not row.omissions:
        return []
    # Pause release writes under READ COMMITTED. A later statement can see new trials.
    if not repeatable:
        return None
    omitted = _omitted_ids(row.omissions)
    if omitted is None:
        return None
    sources = sa.select(sa.func.unnest(uuid_array(omitted)).label("trial_id"))
    if row.dirty_ids:
        links = group_job_membership(
            group_ids=sa.select(sa.func.unnest(uuid_array(row.dirty_ids)))
        )
        added = (
            sa.select(TrialOutcome.trial_id)
            .join(links, links.c.job_id == TrialOutcome.root_agent_job_id)
            .where(sa.or_(TrialOutcome.eligible, TrialOutcome.ungraded))
        )
        candidates = sources.union(added).subquery()
    else:
        candidates = sources.subquery()
    return list(
        await session.scalars(
            sa.select(candidates.c.trial_id).where(
                candidates.c.trial_id != sa.all_(uuid_array(page_trial_ids))
            )
        )
    )
