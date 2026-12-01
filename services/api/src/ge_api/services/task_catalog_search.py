"""Search the public catalog: tasks in current publications and in published Community
benchmarks, across every benchmark."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import Task, TaskMetadataDocument, TaskTaxonomyAssignment
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
from ge_api.schemas import RunReadinessRead
from ge_api.services.catalog_search import (
    ADMITTED,
    COMMUNITY,
    CURRENT,
    NO_KEYS,
    PUBLISHED,
    CatalogQuery,
    SearchScope,
    facet_term,
    page_of_matches,
    split_words,
)
from ge_api.services.dataset_filters import (
    BENCHMARK_FACET,
    current_publication_ids,
    taxonomy_facet_terms,
    taxonomy_match,
)
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.run_visibility import graded_counts
from ge_api.services.task_access import (
    public_benchmark,
    public_member,
    unapproved_origin,
)
from ge_core.models.task import TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

#: Each bound a search may set, on the fact it bounds. An undeclared limit is unknown,
#: so a bound leaves it out; a task declaring no GPUs asks for none.
LIMIT_COLUMNS: Mapping[str, Any] = {
    "max_agent_timeout_sec": Task.declared_agent_timeout_sec,
    "max_cpus": Task.declared_cpus,
    "max_memory_mb": Task.declared_memory_mb,
    "max_gpus": sa.func.coalesce(Task.declared_gpus, 0),
    "max_mcp_servers": Task.declared_mcp_servers,
    "max_instruction_bytes": Task.declared_instruction_bytes,
}

#: Follows a Community benchmark's name wherever the builder names it, so a dataset
#: of the same name stays a separate benchmark.
COMMUNITY_SUFFIX = " (Community)"

#: Postgres's SQLSTATE for a regular expression it cannot compile.
INVALID_REGULAR_EXPRESSION = "2201B"

#: Postgres's SQLSTATE for a statement its time limit cancelled.
QUERY_CANCELED = "57014"

#: How long one statement of a grep may run. Over 152,842 real records an ordinary
#: pattern took at most 0.71 s unindexed, and four back-references passed 30 s.
GREP_TIME_LIMIT_MS = 30_000

#: The familiar word boundaries as Postgres spells them; alone, it reads `\b` as a
#: backspace and `\B` as a backslash, so the usual spellings would find nothing.
WORD_BOUNDARIES = {"b": r"\y", "B": r"\Y"}


def grep_regex(pattern: str) -> str:
    """*pattern* as Postgres runs it: `^` and `$` hold to a line, and the familiar
    word boundaries are respelled."""
    # Review (Gitar, PR 1651): `[\b]` comes out as `[\y]`, which Postgres refuses with
    # its reason. No stored document holds a backspace, so brackets need no tokenizer.
    words = re.sub(
        r"(?<!\\)((?:\\\\)*)\\([bB])",
        lambda found: found[1] + WORD_BOUNDARIES[found[2]],
        pattern,
    )
    return f"(?n){words}"


class GrepTooSlow(Exception):
    """A grep ran past `GREP_TIME_LIMIT_MS`; the message is written for the agent."""


@dataclass(frozen=True, slots=True)
class CatalogFilters:
    """What a catalog search narrows by; each field is its own condition."""

    q: str = ""
    patterns: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    environments: tuple[str, ...] = ()
    benchmarks: tuple[str, ...] = ()
    limits: Mapping[str, float] = field(default_factory=dict)
    no_required_keys: bool = False
    include_not_runnable: bool = False
    task_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogRow:
    """One task: its benchmark, labels, graded trials, admission and document."""

    task: Task
    benchmark: str
    labels: Mapping[str, tuple[str, ...]]
    graded_trial_count: int
    readiness: RunReadinessRead
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CatalogPage:
    """One page, the total across pages, and that total per benchmark."""

    rows: tuple[CatalogRow, ...]
    total: int
    by_benchmark: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class GrepHit:
    """One task a grep found, and the lines of its metadata that matched."""

    task: Task
    benchmark: str
    matched: tuple[str, ...]
    metadata: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class GrepPage:
    """One page of hits, the total across pages, and that total per benchmark."""

    hits: tuple[GrepHit, ...]
    total: int
    by_benchmark: Mapping[str, int]


def best_summary(task: Task, metadata: Mapping[str, Any] | None) -> str | None:
    """The generated summary when the task has one, else the author's own."""
    generated = metadata["judgment"].get("summary") if metadata else None
    return generated or task.summary


def public_catalog_task() -> tuple[sa.ColumnElement[bool], ...]:
    """An unsuperseded public task or published Community benchmark member; a caller's
    own access never widens this."""
    return (
        sa.or_(Task.visibility == TaskVisibility.BENCHMARK, public_member()),
        Task.superseded_by_task_id.is_(None),
    )


def pattern_match_set(patterns: Sequence[str]) -> sa.Select[tuple[UUID]]:
    """Tasks whose generated metadata holds every one of *patterns*."""
    return sa.select(TaskMetadataDocument.task_id).where(
        *[
            TaskMetadataDocument.search_text.regexp_match(
                grep_regex(pattern), flags="i"
            )
            for pattern in patterns
        ]
    )


def _index_query(filters: CatalogFilters) -> CatalogQuery:
    """*filters* as one index lookup, the same conditions `_members` applies."""
    axes = (
        (TaxonomyAxis.DOMAIN, filters.domains),
        (TaxonomyAxis.CAPABILITY, filters.capabilities),
        (TaxonomyAxis.ENVIRONMENT, filters.environments),
    )
    required = (
        (True, CURRENT),
        (filters.no_required_keys, NO_KEYS),
        (not filters.include_not_runnable, ADMITTED),
    )
    named = tuple(facet_term(BENCHMARK_FACET, name) for name in filters.benchmarks)
    return CatalogQuery(
        split_words(filters.q),
        SearchScope.BUILDER_TASKS,
        (
            *((term,) for held, term in required if held),
            (PUBLISHED, COMMUNITY),
            *(taxonomy_facet_terms(axis, values) for axis, values in axes if values),
            *((named,) if named else ()),
        ),
        filters.limits,
    )


def _members(filters: CatalogFilters) -> sa.Select[tuple[UUID, str]]:
    """Each match once, under the first by name of its current benchmarks and published
    Community benchmarks."""
    conditions: list[sa.ColumnElement[bool]] = [Task.superseded_by_task_id.is_(None)]
    if filters.domains:
        conditions.append(taxonomy_match(TaxonomyAxis.DOMAIN, filters.domains))
    if filters.capabilities:
        conditions.append(taxonomy_match(TaxonomyAxis.CAPABILITY, filters.capabilities))
    if filters.environments:
        conditions.append(
            taxonomy_match(TaxonomyAxis.ENVIRONMENT, filters.environments)
        )
    if filters.patterns:
        conditions.append(Task.task_id.in_(pattern_match_set(filters.patterns)))
    conditions.extend(
        LIMIT_COLUMNS[name] <= bound for name, bound in filters.limits.items()
    )
    if filters.no_required_keys:
        conditions.append(sa.func.cardinality(Task.declared_env_names) == 0)
    if not filters.include_not_runnable:
        conditions.append(admitted_by_columns())
    if filters.task_ids:
        # One array parameter: a list past 32,767 ids would break one bind per id.
        ids = sa.bindparam("ids", list(filters.task_ids), type_=ARRAY(sa.Uuid))
        conditions.append(Task.task_id == sa.any_(ids))
    # A dataset named `X (Community)` would share Community `X`'s label and count with
    # it, as same-named Community benchmarks do; no publication name has a parenthesis.
    community = sa.func.concat(CustomBenchmark.name, COMMUNITY_SUFFIX)
    named = (
        (Publication.name.in_(filters.benchmarks), community.in_(filters.benchmarks))
        if filters.benchmarks
        else (sa.true(), sa.true())
    )
    # The memberships are unioned first, so each task condition runs once.
    both = sa.union_all(
        sa.select(
            Membership.task_id,
            Membership.task_digest.label("digest"),
            Publication.name.label("benchmark"),
            sa.true().label("published"),
        )
        .join(Publication, Publication.dataset_id == Membership.dataset_id)
        .where(Publication.dataset_id.in_(current_publication_ids()), named[0]),
        sa.select(
            CustomBenchmarkTask.task_id,
            CustomBenchmarkTask.task_digest,
            community,
            sa.false(),
        )
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(
            public_benchmark(),
            ~unapproved_origin(CustomBenchmarkTask.task_id),
            named[1],
        ),
    ).subquery()
    return (
        sa.select(Task.task_id, both.c.benchmark)
        .join(
            both,
            sa.and_(both.c.task_id == Task.task_id, both.c.digest == Task.digest),
        )
        .where(
            sa.or_(~both.c.published, Task.visibility == TaskVisibility.BENCHMARK),
            *conditions,
        )
        .distinct(Task.task_id)
        .order_by(Task.task_id, both.c.benchmark)
    )


async def catalog_tasks(
    session: AsyncSession,
    task_ids: Sequence[UUID],
    *,
    include_not_runnable: bool = False,
) -> dict[UUID, tuple[Task, str]]:
    """Of *task_ids*, those a search could return now, each with its benchmark."""
    if not task_ids:
        return {}
    hits = _members(
        CatalogFilters(
            task_ids=tuple(task_ids), include_not_runnable=include_not_runnable
        )
    ).subquery()
    rows = await session.execute(
        sa.select(Task, hits.c.benchmark).join(hits, hits.c.task_id == Task.task_id)
    )
    return {task.task_id: (task, name) for task, name in rows.tuples()}


async def benchmark_tasks(session: AsyncSession, label: str) -> list[Task]:
    """Every task a search under the benchmark *label* could return, runnable or not."""
    hits = _members(
        CatalogFilters(benchmarks=(label,), include_not_runnable=True)
    ).subquery()
    return list(
        await session.scalars(
            sa.select(Task).join(hits, hits.c.task_id == Task.task_id)
        )
    )


async def _labels(
    session: AsyncSession, task_ids: list[UUID]
) -> dict[UUID, dict[str, tuple[str, ...]]]:
    """Each task's controlled labels by axis."""
    found: dict[UUID, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    assignments = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
        )
        .where(
            TaskTaxonomyAssignment.task_id.in_(task_ids),
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
        .order_by(TaskTaxonomyAssignment.term_key)
    )
    for task_id, axis, key in assignments.tuples():
        term = TAXONOMY_REGISTRY.term(TaxonomyAxis(axis), key)
        found[task_id][axis].append(term.label if term else key)
    return {
        task_id: {axis: tuple(labels) for axis, labels in axes.items()}
        for task_id, axes in found.items()
    }


async def _hits(
    session: AsyncSession,
    filters: CatalogFilters,
    seed: str,
    limit: int,
    offset: int,
) -> tuple[dict[str, int], dict[UUID, str]]:
    """The count per benchmark and one page of tasks with their benchmarks, ordered by
    *seed*, from one read of the matches: finding them is the slow part of a search."""
    # Review (Codex, PR 1331): no cap on searches per session. A cap needs a measured
    # problem here and none is recorded: the chat is admin-only, and a search holds one
    # connection for one to two seconds.
    hits = _members(filters).cte("catalog_hits")
    tally = (
        sa.select(hits.c.benchmark, sa.func.count().label("tasks"))
        .group_by(hits.c.benchmark)
        .subquery()
    )
    # Every match hashes the seed, so a long one must not multiply by the catalog.
    salt = hashlib.sha256(seed.encode()).hexdigest()
    rank = sa.func.md5(sa.func.concat(sa.cast(hits.c.task_id, sa.Text), salt))
    page = (
        sa.select(hits.c.task_id, hits.c.benchmark, rank.label("rank"))
        .order_by(rank)
        .limit(limit)
        .offset(offset)
        .subquery()
    )
    pair = sa.func.jsonb_build_array(page.c.task_id, page.c.benchmark)
    counts, picked = (
        await session.execute(
            sa.select(
                sa.select(
                    sa.func.jsonb_object_agg(
                        tally.c.benchmark, tally.c.tasks, type_=JSONB
                    )
                ).scalar_subquery(),
                sa.select(
                    sa.func.jsonb_agg(
                        aggregate_order_by(pair, page.c.rank), type_=JSONB
                    )
                ).scalar_subquery(),
            )
        )
    ).one()
    return counts or {}, {UUID(task_id): name for task_id, name in picked or ()}


async def _documents(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, Mapping[str, Any]]:
    """The generated documents of *task_ids*; a task with none is simply absent."""
    rows = await session.execute(
        sa.select(TaskMetadataDocument.task_id, TaskMetadataDocument.document).where(
            TaskMetadataDocument.task_id.in_(task_ids)
        )
    )
    return {task_id: document for task_id, document in rows.tuples()}


async def pattern_problem(session: AsyncSession, patterns: Sequence[str]) -> str | None:
    """The database's reason for refusing one of *patterns*, in its own words; a
    savepoint keeps the refusal from ending the chat's transaction."""
    for pattern in patterns:
        check = sa.literal("").regexp_match(grep_regex(pattern), flags="i")
        try:
            async with session.begin_nested():
                await session.execute(sa.select(check))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != INVALID_REGULAR_EXPRESSION:
                raise
            # Review (Gitar, PR 1651): `orig` is the driver's error and holds no SQL,
            # so another message format could only add its class name to the 422.
            return f"{pattern}: {str(exc.orig).split('>: ', 1)[-1]}"
    return None


async def matched_lines(
    session: AsyncSession, task_ids: Sequence[UUID], patterns: Sequence[str]
) -> dict[UUID, tuple[str, ...]]:
    """Each task's lines holding any of *patterns*, in the order its text has them."""
    lines = (
        sa.func.regexp_split_to_table(TaskMetadataDocument.search_text, "\n")
        .table_valued("line", with_ordinality="position")
        .render_derived()
        .lateral()
    )
    rows = await session.execute(
        sa.select(TaskMetadataDocument.task_id, lines.c.line)
        .join(lines, sa.true())
        .where(
            TaskMetadataDocument.task_id.in_(task_ids),
            sa.or_(
                *[
                    lines.c.line.regexp_match(grep_regex(pattern), flags="i")
                    for pattern in patterns
                ]
            ),
        )
        .order_by(TaskMetadataDocument.task_id, lines.c.position)
    )
    found: dict[UUID, list[str]] = defaultdict(list)
    for task_id, line in rows.tuples():
        found[task_id].append(line)
    return {task_id: tuple(held) for task_id, held in found.items()}


@asynccontextmanager
async def _grep_time_limit(
    session: AsyncSession, patterns: Sequence[str]
) -> AsyncIterator[None]:
    """Hold the enclosed reads to `GREP_TIME_LIMIT_MS`; the savepoint keeps a cancelled
    read from ending the chat's transaction, and the setting goes back after it."""
    setting = "statement_timeout"
    try:
        async with session.begin_nested():
            earlier = await session.scalar(sa.select(sa.func.current_setting(setting)))
            await session.execute(
                sa.select(sa.func.set_config(setting, f"{GREP_TIME_LIMIT_MS}ms", True))
            )
            yield
            await session.execute(sa.select(sa.func.set_config(setting, earlier, True)))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != QUERY_CANCELED:
            raise
        raise GrepTooSlow(
            f"Stopped after {GREP_TIME_LIMIT_MS / 1000:g} s: {', '.join(patterns)}. "
            "A chain of back-references is what runs this long; search without one."
        ) from exc


async def grep_catalog(
    session: AsyncSession,
    filters: CatalogFilters,
    *,
    seed: str,
    limit: int,
    offset: int,
) -> GrepPage:
    """A page of the tasks whose metadata holds every pattern, ordered by *seed*."""
    async with _grep_time_limit(session, filters.patterns):
        by_benchmark, picked = await _hits(session, filters, seed, limit, offset)
        ids = list(picked)
        lines = await matched_lines(session, ids, filters.patterns)
    found = await session.scalars(sa.select(Task).where(Task.task_id.in_(ids)))
    read = {task.task_id: task for task in found}
    documents = await _documents(session, ids)
    return GrepPage(
        hits=tuple(
            GrepHit(
                task=read[task_id],
                benchmark=benchmark,
                matched=lines.get(task_id, ()),
                metadata=documents.get(task_id),
            )
            for task_id, benchmark in picked.items()
            if task_id in read
        ),
        total=sum(by_benchmark.values()),
        by_benchmark=by_benchmark,
    )


async def search_catalog(
    session: AsyncSession,
    filters: CatalogFilters,
    *,
    seed: str,
    limit: int,
    offset: int,
) -> CatalogPage:
    """A page in the order *seed* gives, so one page is a fair sample of its matches."""
    if split_words(filters.q):
        by_benchmark, picked = await page_of_matches(
            _index_query(filters),
            filters.benchmarks,
            seed=seed,
            limit=limit,
            offset=offset,
        )
    else:
        by_benchmark, picked = await _hits(session, filters, seed, limit, offset)
    # The index can be behind: a task made private since it was built stops here.
    found = await session.scalars(
        sa.select(Task).where(Task.task_id.in_(picked), *public_catalog_task())
    )
    read = {task.task_id: task for task in found}
    tasks = [read[task_id] for task_id in picked if task_id in read]
    graded = await graded_counts(session, None, tasks)
    labels = await _labels(session, [task.task_id for task in tasks])
    readiness = await run_readiness(session, tasks)
    documents = await _documents(session, [task.task_id for task in tasks])
    return CatalogPage(
        rows=tuple(
            CatalogRow(
                task=task,
                benchmark=picked[task.task_id],
                labels=labels.get(task.task_id, {}),
                graded_trial_count=graded.get((task.org, task.name), (0, 0))[1],
                readiness=readiness[task.task_id],
                metadata=documents.get(task.task_id),
            )
            for task in tasks
        ),
        total=sum(by_benchmark.values()),
        by_benchmark=by_benchmark,
    )
