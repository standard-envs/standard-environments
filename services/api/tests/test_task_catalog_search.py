"""Catalog search: what the builder agent can find, and what it can never see."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import CURATOR, _classify, _digest, _member, _publication
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskMetadataDocument,
    TaskTaxonomyAssignment,
)
from ge_api.db.tables.task_metadata import SEARCH_LINES
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.task_catalog_search import (
    COMMUNITY_SUFFIX,
    LIMIT_COLUMNS,
    CatalogFilters,
    catalog_tasks,
    grep_catalog,
    matched_lines,
    pattern_match_set,
    pattern_problem,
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


class _Index:
    """Holds this test's way of building the search index."""

    build = None


@pytest.fixture(autouse=True)
def _index_for_text_searches(index_catalog) -> None:
    """A text search reads the index, so each test can build one from its catalog."""
    _Index.build = index_catalog


async def _search(session, filters=None, seed="s", limit=50, offset=0):
    """Run one search after pending fixtures reach the database and the index."""
    await session.flush()
    if filters is not None and filters.q:
        await _Index.build(session)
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


#: A published benchmark's columns, as an admin's publish writes them.
PUBLISHED_STATE = {"visibility": "public", "published_by": CURATOR}


async def community(
    session,
    tasks: int,
    *,
    name="RandomBench",
    seed="c",
    owner=CURATOR,
    forked_from: str | None = None,
    **state,
) -> list[Task]:
    """A Community benchmark of private forks, of the version *forked_from* names when
    given, published unless *state* says not."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=name,
        description=f"Picks sampled for {name}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        published_at=(
            datetime.now(UTC) if state.get("visibility", "public") == "public" else None
        ),
        **{**PUBLISHED_STATE, **state},
    )
    session.add(benchmark)
    await session.flush()
    members = []
    for ordinal in range(tasks):
        task = Task(
            org="harbor",
            name=f"fork-{seed}-{ordinal}",
            version=1,
            digest=_digest(f"fork-{seed}-{ordinal}"),
            archive_digest=_digest(f"fork-{seed}-a-{ordinal}"),
            contributor_id=CURATOR,
            title=f"Fork {seed}{ordinal}",
            domain="office",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.CONTRIBUTED,
            forked_from_digest=forked_from,
        )
        task.visibility = TaskVisibility.PRIVATE
        session.add(task)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        members.append(_admit(task))
    await session.flush()
    return members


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


@pytest.mark.parametrize("q", ["", "quarterly"])
async def test_a_benchmark_only_domain_matches_only_a_legacy_labelled_task(
    session, users, q
) -> None:
    """No classified task carries Multiple; a legacy domain of it matches like any."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    capability = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0]
    assigned, legacy = await _catalog(session, 2)
    await _classify(session, assigned, domain=domain.key, capability=capability.key)
    assigned.title = legacy.title = "Quarterly reconciliation"
    legacy.domain = "multiple"

    page = await _search(session, CatalogFilters(domains=("multiple",), q=q))

    assert _names(page) == {legacy.name}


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


def metadata_record(
    *,
    summary: str = "Compose a short video of a cat in an airport terminal.",
    deliverable: str = "An h264 mp4 video at /app/output.mp4.",
    software: tuple[str, ...] = (),
    servers: tuple[str, ...] = (),
    difficulty: str | None = None,
    grading: str = "judge",
) -> dict:
    """A document as `task-metadata export` writes it, copied from a2-bench/0005."""
    return {
        "mcp": {
            "count": len(servers),
            "hints": [],
            "gateway": None,
            "servers": [
                {
                    "via": "task.toml",
                    "name": name,
                    "endpoint": "/usr/local/bin/apex-mcp",
                    "transport": "stdio",
                }
                for name in servers
            ],
            "tool_count": None,
            "declaration": "declared" if servers else "none",
            "declared_entries": len(servers),
        },
        "task": "0005",
        "shape": {
            "steps": 0,
            "language": None,
            "artifacts": 1,
            "file_types": {"mp4": 1},
            "required_keys": [],
            "files_mentioned": ["/app/output.mp4"],
        },
        "schema": 1,
        "dataset": "a2-bench",
        "grading": {
            "nop": "untested",
            "style": grading,
            "metric": None,
            "oracle": "untested",
            "criteria": None,
            "evidence": ["tests:judge prompt"],
            "has_solution": True,
            "separate_verifier": True,
        },
        "declared": {
            "tags": ["video-generation"],
            "title": None,
            "domain": None,
            "source": None,
            "authors": ["Skywork/A2-Bench"],
            "license": "Apache-2.0",
            "category": None,
            "difficulty": difficulty,
            "description": "Elements-to-Video.",
        },
        "judgment": {
            "skills": ["motion plausibility"],
            "summary": summary,
            "keywords": ["image-to-video"],
            "software": list(software),
            "deliverable": deliverable,
            "instruction_language": "en",
        },
        "extractor": "0.1.0",
        "task_name": "a2-bench/0005",
        "environment": {
            "cpus": 2,
            "gpus": 0,
            "compose": False,
            "workdir": None,
            "internet": "public",
            "gpu_types": [],
            "memory_mb": 4096,
            "storage_mb": None,
            "allowed_hosts": None,
            "agent_timeout_sec": 3600,
            "verifier_timeout_sec": 900,
        },
        "task_version": "1.0.1",
        "instruction_chars": 1647,
        "instruction_sha256": "6b10473fa0dfab6233d98d7c47d918596ac12503f05ff9a1c4adbd1d6a12139f",  # noqa: E501
    }


def describe(session, task: Task, **record: object) -> None:
    """Give *task* the generated document the import would store for it."""
    session.add(
        TaskMetadataDocument(
            task_id=task.task_id,
            digest=task.digest,
            instruction_sha256="0" * 64,
            document=metadata_record(**record),
            generator={"plugin": "0.1.6", "model": "claude-haiku-5-5"},
        )
    )


async def test_the_search_text_is_one_named_line_per_field(session, users) -> None:
    """A line break inside a value stays in its line, so `^name:` holds to a field."""
    task = (await _catalog(session, 1))[0]
    describe(
        session,
        task,
        summary="First part.\nSecond part.",
        servers=("slack", "filesystem"),
        difficulty="hard",
    )
    await session.flush()

    text = await session.scalar(
        sa.select(TaskMetadataDocument.search_text).where(
            TaskMetadataDocument.task_id == task.task_id
        )
    )

    lines = text.split("\n")
    assert [line.split(":", 1)[0] for line in lines] == [
        name for name, _value in SEARCH_LINES
    ]
    assert "summary: First part. Second part." in lines
    assert 'mcp_servers: ["slack", "filesystem"]' in lines
    assert "difficulty: hard" in lines
    assert "grading: judge" in lines


@pytest.mark.parametrize(
    "reads",
    [
        pytest.param(lambda: pattern_match_set([r"^mcp_servers:.*slack"]), id="grep"),
    ],
)
async def test_a_grep_can_use_the_trigram_index(session, users, reads) -> None:
    """A grep renders an operator the index serves, so it does not scan every row."""
    await session.execute(sa.text("SET LOCAL enable_seqscan = off"))
    sql = reads().compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )

    plan = await session.scalar(sa.text(f"EXPLAIN (FORMAT JSON) {sql}"))

    assert "ix_task_metadata_documents_search_text" in str(plan)


async def test_a_keyword_reaches_generated_metadata(session, users) -> None:
    """A word only the generated summary holds still finds its task."""
    described, _plain = await _catalog(session, 2)
    describe(session, described, summary="Recover a corrupted Postgres replica")

    page = await _search(session, CatalogFilters(q="postgres replica"))

    assert _names(page) == {described.name}


async def test_a_keyword_matches_a_value_and_never_a_line_name(session, users) -> None:
    """Every document has a `software` line, so the word alone must not match all."""
    described = (await _catalog(session, 1))[0]
    describe(session, described, summary="Compose a short video.")

    page = await _search(session, CatalogFilters(q="software"))

    assert _names(page) == set()


async def test_a_keyword_is_plain_text_in_metadata(session, users) -> None:
    """Regular expression characters in a keyword mean themselves."""
    match, other = await _catalog(session, 2)
    describe(session, match, summary="Build a C++ (gcc) parser")
    describe(session, other, summary="Build a C parser")

    page = await _search(session, CatalogFilters(q="C++ (gcc)"))

    assert _names(page) == {match.name}


async def test_a_row_carries_its_document_and_none_without_one(session, users) -> None:
    """A task with no metadata keeps its place in search, holding nothing extra."""
    described, plain = await _catalog(session, 2)
    describe(session, described, servers=("slack",))

    rows = {row.task.name: row for row in (await _search(session)).rows}

    assert rows[described.name].metadata["mcp"]["count"] == 1
    assert rows[plain.name].metadata is None


async def test_every_pattern_has_to_hold(session, users) -> None:
    """Several patterns narrow, like one grep piped into the next."""
    both, one = await _catalog(session, 2)
    describe(session, both, summary="Migrate a Postgres schema")
    describe(session, one, summary="Tune Postgres indexes")

    page = await _search(session, CatalogFilters(patterns=("postgres", "migrat")))

    assert _names(page) == {both.name}


async def test_a_pattern_holds_to_one_field_by_its_line_name(session, users) -> None:
    """`^name:` reads that field alone, so a mention elsewhere does not count."""
    server, mention = await _catalog(session, 2)
    describe(session, server, servers=("slack", "filesystem"))
    describe(session, mention, summary="Summarize a Slack thread")

    page = await _search(session, CatalogFilters(patterns=(r"^mcp_servers:.*slack",)))

    assert _names(page) == {server.name}


async def test_a_pattern_can_end_at_the_end_of_a_field(session, users) -> None:
    """`$` is the end of the line, which is how a fact is matched exactly."""
    hard, harder = await _catalog(session, 2)
    describe(session, hard, difficulty="hard")
    describe(session, harder, difficulty="hard-ish")

    page = await _search(session, CatalogFilters(patterns=(r"^difficulty: hard$",)))

    assert _names(page) == {hard.name}


async def test_a_community_member_with_metadata_is_grepped(session, users) -> None:
    """Once generated, a member's document is grepped like a catalog task's."""
    (catalog,) = await _catalog(session, 1)
    described, plain = await community(session, 2)
    describe(session, catalog, summary="Tune Postgres indexes")
    describe(session, described, summary="Migrate a Postgres schema")
    plain.summary = "Migrate a Postgres schema"
    await session.flush()

    page = await grep_catalog(
        session, CatalogFilters(patterns=("migrat",)), seed="s", limit=50, offset=0
    )

    assert [(hit.task.name, hit.benchmark, hit.matched) for hit in page.hits] == [
        (
            described.name,
            "RandomBench" + COMMUNITY_SUFFIX,
            ("summary: Migrate a Postgres schema",),
        )
    ]


async def test_a_task_with_no_metadata_cannot_match_a_pattern(session, users) -> None:
    """Patterns read the document, so a task without one is left out."""
    described, plain = await _catalog(session, 2)
    describe(session, described)
    plain.summary = "A cat in an airport terminal"

    page = await _search(session, CatalogFilters(patterns=("terminal",)))

    assert _names(page) == {described.name}


async def test_a_pattern_narrows_beside_the_other_filters(session, users) -> None:
    """A benchmark filter and a pattern both have to hold."""
    mine = (await _catalog(session, 1, name="bench-a", seed="a"))[0]
    theirs = (await _catalog(session, 1, name="bench-b", seed="b"))[0]
    describe(session, mine, summary="Rotate the keys")
    describe(session, theirs, summary="Rotate the keys")

    page = await _search(
        session, CatalogFilters(patterns=("rotate",), benchmarks=("bench-a",))
    )

    assert _names(page) == {mine.name}


async def test_a_familiar_word_boundary_means_a_word(session, users) -> None:
    """In Postgres `\\b` is a backspace, so the usual spelling would find nothing."""
    word, longer = await _catalog(session, 2)
    describe(session, word, software=("Go",))
    describe(session, longer, summary="Going through the ledgers")

    page = await _search(session, CatalogFilters(patterns=(r"\bgo\b",)))

    assert _names(page) == {word.name}


async def test_a_familiar_non_boundary_means_inside_a_word(session, users) -> None:
    """In Postgres `\\B` is a literal backslash, so the usual spelling finds nothing."""
    word, longer = await _catalog(session, 2)
    describe(session, word, software=("qzbar",))
    describe(session, longer, summary="Reconcile the xqzbar ledgers")

    page = await _search(session, CatalogFilters(patterns=(r"\Bqzbar",)))

    assert _names(page) == {longer.name}


async def test_the_matched_lines_are_the_ones_a_pattern_found(session, users) -> None:
    """Grep shows why a task matched: its lines holding any pattern."""
    task = (await _catalog(session, 1))[0]
    describe(session, task, summary="Page the on-call", servers=("slack",))
    await session.flush()

    found = await matched_lines(session, [task.task_id], ("on-call", r"^mcp_servers:"))

    assert found[task.task_id] == (
        "summary: Page the on-call",
        'mcp_servers: ["slack"]',
    )


async def test_a_broken_pattern_is_named_and_leaves_the_session_usable(
    session, users
) -> None:
    """The model reads the database's reason, and the chat's transaction survives."""
    await _catalog(session, 1)
    await session.flush()

    problem = await pattern_problem(session, ("fine", "(unclosed"))

    assert "(unclosed" in problem and "parentheses" in problem
    assert (await _search(session)).total == 1


async def test_a_published_community_benchmarks_members_are_found(
    session, users
) -> None:
    """Its members count under its own label, beside the catalog's benchmarks."""
    catalog = await _catalog(session, 1)
    members = await community(session, 2)
    await community(session, 0, name="Empty", seed="e")
    label = "RandomBench" + COMMUNITY_SUFFIX

    page = await _search(session)
    only = await _search(session, CatalogFilters(benchmarks=(label,)))

    assert _names(page) == {catalog[0].name, *(task.name for task in members)}
    assert page.by_benchmark == {"bench-a": 1, label: 2}
    assert _names(only) == {task.name for task in members}
    assert {row.benchmark for row in only.rows} == {label}


@pytest.mark.parametrize("q", ["", "fork"])
async def test_a_member_of_two_community_benchmarks_is_found_once(
    session, users, q
) -> None:
    """A shared member has one home, the first label by name, in both search paths."""
    (member,) = await community(session, 1, name="Beta", seed="b")
    await community(session, 0, name="Alpha", seed="a")
    alpha = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id).where(CustomBenchmark.name == "Alpha")
    )
    session.add(
        CustomBenchmarkTask(
            benchmark_id=alpha,
            ordinal=0,
            task_id=member.task_id,
            task_digest=member.digest,
        )
    )

    page = await _search(session, CatalogFilters(q=q))

    assert [(row.task.name, row.benchmark) for row in page.rows] == [
        (member.name, "Alpha" + COMMUNITY_SUFFIX)
    ]
    assert page.total == 1
    assert page.by_benchmark == {"Alpha" + COMMUNITY_SUFFIX: 1}


async def test_a_community_member_is_found_by_its_words(session, users) -> None:
    """A text search reads the index, which holds the member under its label."""
    await _catalog(session, 1)
    match, other = await community(session, 2)
    match.title = "Quarterly reconciliation"

    page = await _search(session, CatalogFilters(q="quarterly"))

    assert [(row.task.name, row.benchmark) for row in page.rows] == [
        (match.name, "RandomBench" + COMMUNITY_SUFFIX)
    ]
    assert other.name not in _names(page)


@pytest.mark.parametrize(
    "state",
    [
        pytest.param({"visibility": "private", "published_by": None}, id="unpublished"),
        pytest.param({"archived_at": datetime(2026, 11, 1, tzinfo=UTC)}, id="archived"),
        pytest.param(
            {"deletion_started_at": datetime(2026, 11, 1, tzinfo=UTC)}, id="deleting"
        ),
    ],
)
@pytest.mark.parametrize("q", ["", "fork"])
async def test_a_closed_community_benchmarks_members_stay_out(
    session, users, state, q
) -> None:
    """Only a live published benchmark opens its members to the builder."""
    members = await community(session, 1, **state)

    page = await _search(session, CatalogFilters(q=q))

    assert page.total == 0
    assert await catalog_tasks(session, [members[0].task_id]) == {}


@pytest.mark.parametrize("q", ["", "fork"])
async def test_an_unapproved_generated_member_stays_out(session, users, q) -> None:
    """A generated member waits for its security review in both search paths, even
    counting unrunnable members (the database keeps it unaccepted until then)."""
    pending, reviewed = await community(session, 2)
    pending.state = ReviewState.SUBMITTED
    pending.generated_origin = GENERATED_ORIGIN_UNAPPROVED
    everything = CatalogFilters(q=q, include_not_runnable=True)

    page = await _search(session, everything)
    found = await catalog_tasks(
        session, [pending.task_id, reviewed.task_id], include_not_runnable=True
    )

    assert _names(page) == {reviewed.name}
    assert set(found) == {reviewed.task_id}


async def test_a_pick_from_a_community_benchmark_is_admitted(session, users) -> None:
    """`show_picks`, `read_task` and the build re-check a pick through this read."""
    (member,) = await community(session, 1)

    found = await catalog_tasks(session, [member.task_id])

    assert {key: name for key, (_, name) in found.items()} == {
        member.task_id: "RandomBench" + COMMUNITY_SUFFIX
    }
