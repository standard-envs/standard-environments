"""Catalog search: what the builder agent can find, and what it can never see."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from test_dataset_reads_api import CURATOR, _classify, _digest, _member, _publication

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
)
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.task_catalog_search import (
    LIMIT_COLUMNS,
    CatalogFilters,
    search_catalog,
)
from ge_core.conversation_tools import OPERATIONS
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


def _admit(task: Task, **declared: object) -> Task:
    """A task the indexer read, so admission runs it from its image."""
    task.runtime_verifier_environment_mode = "shared"
    task.runtime_has_explicit_steps = False
    task.runtime_image_references = []
    for column, value in declared.items():
        setattr(task, column, value)
    return task


async def _search(session, filters=None, seed="s", limit=50, offset=0):
    """Run one search after pending fixtures reach the database."""
    await session.flush()
    return await search_catalog(
        session, filters or CatalogFilters(), seed=seed, limit=limit, offset=offset
    )


def _names(page) -> set[str]:
    """The task names on a page."""
    return {row.task.name for row in page.rows}


async def _catalog(session, tasks: int, *, name="bench-a", seed="a") -> list[Task]:
    """One current publication with admitted members."""
    dataset = await _publication(session, name=name, seed=seed, task_count=tasks)
    return [
        _admit(await _member(session, dataset, ordinal=ordinal, seed=seed))
        for ordinal in range(tasks)
    ]


async def test_a_private_task_never_appears(session, users) -> None:
    """Covers AE5: search takes no principal, so an admin cannot widen it."""
    dataset = await _publication(session, name="bench", seed="p", task_count=2)
    public = _admit(await _member(session, dataset, ordinal=0, seed="p"))
    private = _admit(
        await _member(
            session,
            dataset,
            ordinal=1,
            seed="p",
            visibility=TaskVisibility.PRIVATE,
            contributor_id=CURATOR,
            provenance=TaskProvenance.CONTRIBUTED,
        )
    )

    page = await _search(session)

    assert _names(page) == {public.name}
    assert private.name not in _names(page)


async def test_a_taxonomy_filter_matches_assigned_and_legacy_tasks(
    session, users
) -> None:
    """The shared predicate: an unclassified task still matches its legacy label."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    capability = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0]
    assigned, legacy, other = await _catalog(session, 3)
    await _classify(session, assigned, domain=domain.key, capability=capability.key)
    legacy.domain = domain.label
    other.domain = "elsewhere"

    page = await _search(session, CatalogFilters(domains=(domain.key,)))

    assert _names(page) == {assigned.name, legacy.name}
    by_name = {row.task.name: row for row in page.rows}
    assert by_name[assigned.name].labels[TaxonomyAxis.DOMAIN.value] == (domain.label,)


@pytest.mark.parametrize(
    "column,value",
    [
        ("title", "Quarterly reconciliation"),
        ("summary", "A quarterly reconciliation of two ledgers"),
        ("tags", ["finance", "quarterly"]),
    ],
)
async def test_a_keyword_matches_title_summary_or_tags(
    session, users, column, value
) -> None:
    """Text search reads the fields a person would describe a task by."""
    match, other = await _catalog(session, 2)
    setattr(match, column, value)

    page = await _search(session, CatalogFilters(q="quarterly"))

    assert _names(page) == {match.name}
    assert other.name not in _names(page)


async def test_a_benchmark_filter_holds_to_that_benchmark(session, users) -> None:
    """Asking for one benchmark leaves the others' tasks out."""
    mine = await _catalog(session, 1, name="bench-a", seed="a")
    await _catalog(session, 1, name="bench-b", seed="b")

    page = await _search(session, CatalogFilters(benchmarks=("bench-a",)))

    assert _names(page) == {mine[0].name}


async def test_an_environment_filter_reads_the_environment_axis(session, users) -> None:
    """An axis with no legacy column matches assignments alone."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    capability = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0]
    term = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.ENVIRONMENT)[0]
    assigned, _other = await _catalog(session, 2)
    await _classify(session, assigned, domain=domain.key, capability=capability.key)
    session.add(
        TaskTaxonomyAssignment(
            task_id=assigned.task_id,
            taxonomy_version=TAXONOMY_REGISTRY.version,
            axis=TaxonomyAxis.ENVIRONMENT.value,
            term_key=term.key,
            classification_id=await session.scalar(
                sa.select(TaskTaxonomyAssignment.classification_id).where(
                    TaskTaxonomyAssignment.task_id == assigned.task_id
                )
            ),
            confidence=0.99,
            is_primary=False,
        )
    )

    page = await _search(session, CatalogFilters(environments=(term.key,)))

    assert _names(page) == {assigned.name}


async def test_two_taxonomy_filters_both_have_to_hold(session, users) -> None:
    """A task with only one of the two labels stays out, and two labels list it once."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    first, second = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[:2]
    both, only_domain = await _catalog(session, 2)
    await _classify(session, both, domain=domain.key, capability=first.key)
    await _classify(session, only_domain, domain=domain.key, capability=second.key)

    page = await _search(
        session, CatalogFilters(domains=(domain.key,), capabilities=(first.key,))
    )

    assert _names(page) == {both.name}


async def test_a_keyword_matches_a_label_with_a_filter_beside_it(
    session, users
) -> None:
    """A label is searchable text, and a task whose two labels hold it lists once."""
    domain, capability = (
        TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0],
        TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0],
    )
    labelled, other = await _catalog(session, 2)
    await _classify(session, labelled, domain=domain.key, capability=capability.key)
    word = domain.label.split()[0]

    page = await _search(session, CatalogFilters(q=word, domains=(domain.key,)))

    assert [row.task.name for row in page.rows] == [labelled.name]
    assert other.name not in _names(await _search(session, CatalogFilters(q=word)))


async def test_old_versions_and_old_publications_stay_out(session, users) -> None:
    """Only a current publication's unsuperseded member is a pick."""
    old = await _publication(
        session, name="bench", version="1.0.0", seed="old", task_count=1
    )
    retired = _admit(await _member(session, old, ordinal=0, seed="old"))
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == old)
        .values(created_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    new = await _publication(
        session, name="bench", version="2.0.0", seed="new", task_count=2
    )
    current = _admit(await _member(session, new, ordinal=0, seed="new"))
    superseded = _admit(await _member(session, new, ordinal=1, seed="new"))
    await session.flush()
    superseded.superseded_by_task_id = current.task_id

    page = await _search(session)

    assert _names(page) == {current.name}
    assert retired.name not in _names(page)


async def test_a_task_in_two_benchmarks_appears_once(session, users) -> None:
    """Membership pins one digest, and the total counts the task once."""
    first = await _publication(session, name="bench-a", seed="two-a", task_count=1)
    second = await _publication(session, name="bench-b", seed="two-b", task_count=1)
    task = _admit(await _member(session, first, ordinal=0, seed="two"))
    session.add(
        CanonicalDatasetTask(
            dataset_id=second,
            ordinal=0,
            source_task_id="upstream-two-b",
            harbor_name="harbor/two-b",
            bundle_path="tasks/two/b",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest("two-b"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["correctness"],
            app_identities=[],
        )
    )

    page = await _search(session)

    assert [row.task.name for row in page.rows] == [task.name]
    assert page.total == 1
    assert page.by_benchmark == {"bench-a": 1}


@pytest.mark.parametrize(
    "limits,kept",
    [
        ({"max_agent_timeout_sec": 600}, "light"),
        ({"max_memory_mb": 2048}, "light"),
        ({"max_cpus": 1}, "light"),
        ({"max_instruction_bytes": 500}, "light"),
        ({"max_mcp_servers": 0}, "light"),
        ({"max_gpus": 0}, "light"),
    ],
)
async def test_each_limit_filter_narrows_by_what_tasks_declare(
    session, users, limits, kept
) -> None:
    """A bound is a number from the agent; none is written here as a threshold."""
    light, heavy = await _catalog(session, 2)
    _admit(
        light,
        name="light",
        declared_agent_timeout_sec=300.0,
        declared_memory_mb=1024,
        declared_cpus=1,
        declared_instruction_bytes=200,
        declared_mcp_servers=0,
    )
    _admit(
        heavy,
        name="heavy",
        declared_agent_timeout_sec=7200.0,
        declared_memory_mb=16384,
        declared_cpus=8,
        declared_instruction_bytes=9000,
        declared_mcp_servers=3,
        declared_gpus=1,
    )

    page = await _search(session, CatalogFilters(limits=limits))

    assert _names(page) == {kept}


def test_the_tool_schema_offers_every_limit_and_no_other() -> None:
    """The agent's filter names and the columns they bound cannot drift apart."""
    properties = OPERATIONS["search_tasks"].arguments["properties"]

    assert {name for name in properties if name.startswith("max_")} == set(
        LIMIT_COLUMNS
    )


async def test_an_undeclared_limit_is_unknown_under_a_bound(session, users) -> None:
    """A task that names no timeout is not shown as a short one."""
    declared, silent = await _catalog(session, 2)
    declared.declared_agent_timeout_sec = 60.0

    page = await _search(
        session, CatalogFilters(limits={"max_agent_timeout_sec": 3600})
    )

    assert _names(page) == {declared.name}
    assert silent.name not in _names(page)


async def test_no_required_keys_leaves_out_a_task_naming_one(session, users) -> None:
    """An unindexed task has an unknown list, so it stays out as well."""
    keyless, needs_key, unindexed = await _catalog(session, 3)
    keyless.declared_env_names = []
    needs_key.declared_env_names = ["E2B_API_KEY"]

    page = await _search(session, CatalogFilters(no_required_keys=True))

    assert _names(page) == {keyless.name}
    assert unindexed.name not in _names(page)


async def test_a_seed_fixes_the_order_and_another_changes_it(session, users) -> None:
    """A page is a fair sample, not the newest ingest, and can be read again."""
    await _catalog(session, 12)

    first = await _search(session, seed="one", limit=6)
    again = await _search(session, seed="one", limit=6)
    other = await _search(session, seed="two", limit=6)

    ids = [row.task.task_id for row in first.rows]
    assert ids == [row.task.task_id for row in again.rows]
    assert ids != [row.task.task_id for row in other.rows]


async def test_pages_walk_the_same_order_without_a_repeat(session, users) -> None:
    """An offset continues the seed's order."""
    tasks = await _catalog(session, 5)

    first = await _search(session, limit=3)
    second = await _search(session, limit=3, offset=3)

    assert _names(first) | _names(second) == {task.name for task in tasks}
    assert not _names(first) & _names(second)


async def test_per_benchmark_counts_add_up_to_the_total(session, users) -> None:
    """The agent can say how a request splits across benchmarks."""
    await _catalog(session, 3, name="bench-a", seed="a")
    await _catalog(session, 2, name="bench-b", seed="b")

    page = await _search(session, limit=1)

    assert page.by_benchmark == {"bench-a": 3, "bench-b": 2}
    assert page.total == 5
    assert len(page.rows) == 1


async def test_a_search_reads_its_matches_once(session, users) -> None:
    """Finding the matches is the slow part, so the counts and page share one read."""
    await _catalog(session, 2)
    await session.flush()
    reads: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Note each statement that finds the matches."""
        if "catalog_hits" in statement:
            reads.append(statement)

    bind = session.get_bind()
    sa.event.listen(bind, "before_cursor_execute", record)
    try:
        page = await _search(session)
    finally:
        sa.event.remove(bind, "before_cursor_execute", record)

    assert len(reads) == 1
    assert (len(page.rows), page.total) == (2, 2)


async def test_a_seed_reaches_the_rank_as_a_fixed_size_digest(session, users) -> None:
    """Every match hashes the seed, so its length must not multiply by the catalog."""
    await _catalog(session, 2)
    await session.flush()
    seed = "s" * 100_000
    sent: list[str] = []

    def record(_conn, _cursor, statement, parameters, *_rest) -> None:
        """Note what each statement that ranks the matches is bound to."""
        if "catalog_hits" in statement:
            sent.append(str(parameters))

    bind = session.get_bind()
    sa.event.listen(bind, "before_cursor_execute", record)
    try:
        page = await _search(session, seed=seed)
    finally:
        sa.event.remove(bind, "before_cursor_execute", record)

    assert seed not in sent[0]
    assert page.total == 2


async def test_a_page_past_the_end_keeps_the_counts(session, users) -> None:
    """An agent walking off the last page still reads how many tasks matched."""
    await _catalog(session, 2)

    page = await _search(session, offset=50)

    assert page.rows == ()
    assert (page.total, dict(page.by_benchmark)) == (2, {"bench-a": 2})


async def test_a_search_with_no_match_is_empty(session, users) -> None:
    """No hits at all reads as an empty page, not a failure."""
    await _catalog(session, 1)

    page = await _search(session, CatalogFilters(q="nothing-holds-this"))

    assert (page.rows, page.total, dict(page.by_benchmark)) == ((), 0, {})


async def test_a_task_failing_admission_needs_asking_for(session, users) -> None:
    """Excluded by default, and marked not runnable when asked for."""
    admitted, on_demand = await _catalog(session, 2)
    on_demand.runtime_image_policy = "on_demand"

    default = await _search(session)
    everything = await _search(session, CatalogFilters(include_not_runnable=True))

    assert _names(default) == {admitted.name}
    rows = {row.task.name: row for row in everything.rows}
    assert rows[admitted.name].readiness.runnable is True
    assert rows[on_demand.name].readiness.runnable is False


@pytest.mark.parametrize(
    "state,policy,indexed,archived",
    [
        (ReviewState.DRAFT, None, True, True),
        (ReviewState.DRAFT, None, False, True),
        (ReviewState.DRAFT, "on_demand", True, True),
        (ReviewState.ACCEPTED, "on_demand", True, True),
        (ReviewState.ACCEPTED, None, False, True),
        (ReviewState.ACCEPTED, None, True, False),
    ],
)
async def test_the_admission_predicate_agrees_with_run_readiness(
    session, users, state, policy, indexed, archived
) -> None:
    """Search's SQL and the launch's rule cannot drift apart on a catalog task."""
    task = (await _catalog(session, 1))[0]
    task.state, task.runtime_image_policy = state, policy
    if not indexed:
        task.runtime_image_references = None
    if not archived:
        task.archive_digest = None
    await session.flush()

    admitted = await session.scalar(
        sa.select(admitted_by_columns()).where(Task.task_id == task.task_id)
    )
    readiness = await run_readiness(session, [task])

    assert admitted is readiness[task.task_id].runnable
