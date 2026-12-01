"""One catalog snapshot becomes one index version: what goes in and how it is stored."""

from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg
import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _classify, _member, _publication
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import visitors
from test_task_catalog_search import _admit, _catalog, community, describe

from ge_api.db.tables import CatalogSearchIndexVersion, Task
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
from ge_api.services.catalog_search import (
    PUBLISHED,
    READY_CHANNEL,
    CatalogIndex,
    CatalogQuery,
    SearchScope,
    matching_task_ids,
)
from ge_api.services.catalog_search_build import (
    publish_catalog_index,
    read_catalog_into,
    task_rows,
)
from ge_api.services.task_catalog_search import (
    COMMUNITY_SUFFIX,
    CatalogFilters,
    search_catalog,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

_WORD = "sharedword"


async def _names(session, filters: CatalogFilters) -> set[str]:
    """The task names a search returns."""
    page = await search_catalog(session, filters, seed="s", limit=100, offset=0)
    return {row.task.name for row in page.rows}


@pytest.mark.parametrize(
    "narrowing",
    [
        pytest.param({}, id="nothing"),
        pytest.param({"domains": ("domain",)}, id="domain"),
        pytest.param({"domains": ("label",)}, id="domain-label"),
        pytest.param({"capabilities": ("capability",)}, id="capability"),
        pytest.param({"benchmarks": ("bench-b",)}, id="benchmark"),
        pytest.param(
            {"benchmarks": ("RandomBench" + COMMUNITY_SUFFIX,)}, id="community"
        ),
        pytest.param({"limits": {"max_cpus": 2}}, id="limit"),
        pytest.param({"limits": {"max_gpus": 0}}, id="limit-coalesced"),
        pytest.param({"no_required_keys": True}, id="no-keys"),
        pytest.param({"include_not_runnable": True}, id="not-runnable"),
    ],
)
async def test_index_filters_equal_the_sql_filters(
    session, users, index_catalog, narrowing
) -> None:
    """Every filter finds through the index exactly what the SQL path finds (R9)."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    capability = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0]
    resolved = {
        name: tuple(
            {"domain": domain.key, "label": domain.label}.get(
                value, capability.key if value == "capability" else value
            )
            for value in values
        )
        if name in ("domains", "capabilities")
        else values
        for name, values in narrowing.items()
    }
    first = await _catalog(session, 3, name="bench-a", seed="a")
    second = await _catalog(session, 2, name="bench-b", seed="b")
    shared = await community(session, 2)
    tasks = [*first, *second, *shared]
    for task in tasks:
        task.summary = f"holds the {_WORD} here"
    await _classify(session, first[0], domain=domain.key, capability=capability.key)
    first[1].domain = domain.label
    first[1].declared_cpus, first[1].declared_env_names = 1, []
    first[2].declared_cpus, first[2].declared_env_names = 8, ["KEY"]
    second[0].state = ReviewState.SUBMITTED
    second[0].runtime_verifier_environment_mode = None
    shared[1].declared_cpus, shared[1].declared_env_names = 8, ["KEY"]
    await session.flush()
    await index_catalog(session)

    through_sql = await _names(session, CatalogFilters(**resolved))
    through_index = await _names(session, CatalogFilters(q=_WORD, **resolved))

    assert through_index == through_sql


async def test_two_published_benchmarks_of_one_name_count_as_one_label(
    session, users, index_catalog
) -> None:
    """Names are unique per owner only, so both paths count one label across owners."""
    tasks = [
        *await community(session, 2, seed="c"),
        *await community(session, 1, seed="d", owner="dev-contributor"),
    ]
    for task in tasks:
        task.summary = f"holds the {_WORD} here"
    await session.flush()
    await index_catalog(session)

    found = [
        (
            await search_catalog(session, filters, seed="s", limit=0, offset=0)
        ).by_benchmark
        for filters in (CatalogFilters(), CatalogFilters(q=_WORD))
    ]

    assert found == [{"RandomBench" + COMMUNITY_SUFFIX: 3}] * 2


async def test_a_task_made_private_after_the_build_is_not_shown(
    session, users, index_catalog
) -> None:
    """Covers AE3: an out-of-date index cannot show a task someone lost access to."""
    kept, hidden = await _catalog(session, 2)
    kept.summary = hidden.summary = f"both hold {_WORD}"
    await index_catalog(session)
    hidden.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert await _names(session, CatalogFilters(q=_WORD)) == {kept.name}


async def test_a_text_search_sends_postgres_no_text_match(
    session, users, index_catalog
) -> None:
    """R11: Postgres reads the rows shown, and no statement matches task text."""
    match, _other = await _catalog(session, 2)
    match.summary = f"holds {_WORD} here"
    await index_catalog(session)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement the search sends."""
        statements.append(statement)

    bind = (await session.connection()).sync_connection
    sa.event.listen(bind, "before_cursor_execute", record)
    try:
        found = await _names(session, CatalogFilters(q=_WORD))
    finally:
        sa.event.remove(bind, "before_cursor_execute", record)

    assert found == {match.name}
    assert statements
    assert not [sql for sql in statements if "ILIKE" in sql.upper() or "~*" in sql]


async def test_a_stored_version_opens_after_its_trip_through_storage(
    session, users, bundle_storage, tmp_path
) -> None:
    """R15: what a replica extracts is a complete index, hidden files included."""
    match, _other = await _catalog(session, 2)
    match.summary = f"holds {_WORD} here"
    await session.flush()
    await read_catalog_into(session, tmp_path / "built")

    stored = await bundle_storage.put_dir(tmp_path / "built")
    await bundle_storage.extract_dir(stored.digest, tmp_path / "copy")

    index = CatalogIndex(tmp_path / "copy", stored.digest)
    assert index.task_ids(CatalogQuery((_WORD,), SearchScope.BUILDER_TASKS)) == [
        match.task_id
    ]


async def test_a_private_task_is_not_in_the_index(
    session, users, index_catalog
) -> None:
    """R8 keeps private tasks in Postgres; the index holds the public catalog."""
    public, private = await _catalog(session, 2)
    public.title = private.title = f"title with {_WORD}"
    private.visibility = TaskVisibility.PRIVATE
    await index_catalog(session)

    found = await matching_task_ids(CatalogQuery((_WORD,), SearchScope.TASK_LIST))

    assert found == [public.task_id]


async def test_each_field_holds_what_its_path_reads(
    session, users, index_catalog
) -> None:
    """Taxonomy labels and benchmark text reach search, line names do not."""
    domain = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0]
    dataset = await _publication(session, name="ledgers", seed="f", task_count=2)
    labelled = _admit(await _member(session, dataset, ordinal=0, seed="f"))
    plain = _admit(await _member(session, dataset, ordinal=1, seed="f"))
    capability = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0]
    await _classify(session, labelled, domain=domain.key, capability=capability.key)
    describe(session, plain, summary="Compose a short video.")
    await index_catalog(session)

    async def found(word: str, scope: SearchScope) -> set[str]:
        """The names a lookup returns."""
        ids = await matching_task_ids(CatalogQuery((word.lower(),), scope))
        rows = await session.scalars(sa.select(Task.name).where(Task.task_id.in_(ids)))
        return set(rows)

    assert await found(domain.label.split()[0], SearchScope.BUILDER_TASKS) == {
        labelled.name
    }
    assert await found("software", SearchScope.BUILDER_TASKS) == set()
    assert await found("ledgers", SearchScope.BENCHMARKS_PAGE) == {
        labelled.name,
        plain.name,
    }
    assert await found("ledgers", SearchScope.BUILDER_TASKS) == set()


async def test_a_community_member_stays_off_the_benchmarks_page(
    session, users, index_catalog
) -> None:
    """`/datasets` lists no Community benchmark, so its text search counts no member."""
    (catalog,) = await _catalog(session, 1)
    (member,) = await community(session, 1)
    catalog.title = member.title = f"title with {_WORD}"
    await index_catalog(session)

    page = CatalogQuery((_WORD,), SearchScope.BENCHMARKS_PAGE, ((PUBLISHED,),))
    builder = await _names(session, CatalogFilters(q=_WORD))

    assert await matching_task_ids(page) == [catalog.task_id]
    assert builder == {catalog.name, member.name}


async def test_a_private_dataset_member_a_community_benchmark_holds_is_not_published(
    session, users, index_catalog
) -> None:
    """Indexed for the Community benchmark only: the dataset counts public tasks."""
    dataset = await _publication(session, name="bench-p", seed="p", task_count=0)
    member = await _member(
        session,
        dataset,
        ordinal=0,
        seed="x",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    await community(session, 0)
    benchmark = await session.scalar(sa.select(CustomBenchmark.benchmark_id))
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark,
            ordinal=0,
            task_id=member.task_id,
            task_digest=member.digest,
        )
    )
    _admit(member).title = f"title with {_WORD}"
    await session.flush()
    await index_catalog(session)

    page = CatalogQuery((_WORD,), SearchScope.BENCHMARKS_PAGE, ((PUBLISHED,),))
    found = [
        (
            await search_catalog(session, filters, seed="s", limit=0, offset=0)
        ).by_benchmark
        for filters in (CatalogFilters(), CatalogFilters(q=_WORD))
    ]

    assert await matching_task_ids(page) == []
    assert found == [{"RandomBench" + COMMUNITY_SUFFIX: 1}] * 2


def test_every_task_column_the_index_reads_notifies() -> None:
    """Every read column notifies for a public task and for a published member."""
    read = {
        element.name
        for element in visitors.iterate(task_rows())
        if isinstance(element, sa.Column) and element.table is Task.__table__
    }
    versions = Path(__file__).parents[1] / "migrations/versions"
    public = (versions / "20261109_catalog_search.py").read_text()
    members = (versions / "20261129_catalog_search_community.py").read_text()
    assert "generated_origin" in read
    # In D1 the mark mirrors its origin, whose retained trigger still announces it.
    assert '"skill2env_task_origins",' in public
    for source in (public, members):
        assert read - {"task_id", "generated_origin"} <= {
            word.strip(' ",()\n') for word in source.split()
        }


class _Storage:
    """Stands in for the CAS, keeping digests and which were deleted."""

    def __init__(self, *, same_digest: bool = False) -> None:
        """Nothing stored yet; *same_digest* stands for byte-identical folders."""
        self.stored = 0
        self.deleted: list[str] = []
        self.same_digest = same_digest

    async def put_dir(self, source: Path):
        """Name each stored folder; the folder must be complete."""
        assert (source / "datasets.json").is_file()
        self.stored += 1
        number = 1 if self.same_digest else self.stored
        return type("Stored", (), {"digest": f"sha256:{number}"})()

    async def delete(self, digest: str) -> bool:
        """Record the deletion."""
        self.deleted.append(digest)
        return True


async def test_publishing_announces_each_version_and_keeps_the_newest_two(
    engine, migrated_database, database_url, tmp_path
) -> None:
    """R15: a replica can still fetch the version before the newest; older ones go."""
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    dsn = database_url.replace("postgresql+asyncpg", "postgresql")
    connection = await asyncpg.connect(dsn)
    ready: list[str] = []
    await connection.add_listener(READY_CHANNEL, lambda *args: ready.append(args[3]))
    storage = _Storage()
    try:
        for _ in range(3):
            await publish_catalog_index(sessions, storage, tmp_path)
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        async with sessions() as session:
            kept = set(
                await session.scalars(sa.select(CatalogSearchIndexVersion.digest))
            )
    finally:
        await connection.close()
        async with sessions() as session, session.begin():
            await session.execute(sa.delete(CatalogSearchIndexVersion))

    assert ready == ["sha256:1", "sha256:2", "sha256:3"]
    assert kept == {"sha256:2", "sha256:3"}
    assert storage.deleted == ["sha256:1"]
    assert not list(tmp_path.iterdir())


async def test_an_empty_catalog_can_be_built_twice(
    engine, migrated_database, tmp_path
) -> None:
    """An empty catalog builds byte-identical files, so the same digest comes back."""
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    storage = _Storage(same_digest=True)
    try:
        for _ in range(2):
            await publish_catalog_index(sessions, storage, tmp_path)
        async with sessions() as session:
            kept = list(
                await session.scalars(sa.select(CatalogSearchIndexVersion.digest))
            )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(sa.delete(CatalogSearchIndexVersion))

    assert kept == ["sha256:1"]
    assert not storage.deleted
