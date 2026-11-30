"""Which commits tell search the catalog changed: those that can alter what it holds."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_publishing import _awaiting_review
from test_dataset_reads_api import CURATOR, _classify, _digest, _member, _publication
from test_task_catalog_search import community, describe

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    JobSubmission,
    Skill2EnvTaskOrigin,
    Task,
)
from ge_api.services.catalog_search import CHANGED_CHANNEL
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

_NO_TASK_TO_CHECK = ("canonical_dataset_publications", "datasets")
_NAMING_A_TASK = (
    "task_metadata_documents",
    "task_taxonomy_assignments",
    "canonical_dataset_tasks",
    "skill2env_task_origins",
)
_UPDATE = "UPDATE {table} SET task_id = task_id WHERE task_id = $1"
_DELETE = "DELETE FROM {table} WHERE task_id = $1"
#: A published dataset's membership must stay complete, so a lone member cannot go.
_ROW_WRITES = [
    *[(table, _UPDATE) for table in _NAMING_A_TASK],
    *[
        (table, _DELETE)
        for table in _NAMING_A_TASK
        if table != "canonical_dataset_tasks"
    ],
]


@pytest.fixture
async def session(isolated_engine):
    """Use real commits: a notice crosses only an actual transaction boundary."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        yield db


@pytest.fixture
async def listen(isolated_engine):
    """Collect `catalog_search_changed` notices beside a connection to write through."""
    dsn = isolated_engine.url.set(drivername="postgresql").render_as_string(
        hide_password=False
    )
    connection = await asyncpg.connect(dsn)
    heard: list[str] = []
    await connection.add_listener(CHANGED_CHANNEL, lambda *args: heard.append(args[3]))
    writer = await asyncpg.connect(dsn)
    yield writer, heard
    await writer.close()
    await connection.close()


async def _describe_task(session, task: Task) -> None:
    """Write the rows an import or a fork writes beside the task itself."""
    describe(session, task)
    await _classify(
        session,
        task,
        domain=TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0].key,
        capability=TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0].key,
    )
    job = JobSubmission(
        submitted_by="dev-contributor",
        kind="skill2env_generate",
        harbor_job_config={},
        status=RunStatus.SUCCEEDED,
    )
    session.add(job)
    await session.flush()
    await _awaiting_review(session, task, job)
    # A task leaving private needs its generated origin approved, as production does.
    await session.execute(
        sa.update(Skill2EnvTaskOrigin)
        .where(Skill2EnvTaskOrigin.task_id == task.task_id)
        .values(validated_at=sa.func.now(), security_approved_at=sa.func.now())
    )
    task.generated_origin = "approved"


async def _lone_task(session, seed: str, visibility: TaskVisibility) -> Task:
    """A task in no benchmark, the shape a fork or a private version starts as."""
    task = Task(
        org="harbor",
        name=f"task-{seed}",
        version=1,
        digest=_digest(seed),
        archive_digest=_digest(f"{seed}-archive"),
        contributor_id=CURATOR,
        title=f"Task {seed}",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=(
            TaskProvenance.BENCHMARK_REFERENCE
            if visibility is TaskVisibility.BENCHMARK
            else TaskProvenance.CONTRIBUTED
        ),
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    return task


@pytest.fixture
async def tasks(session, users) -> tuple[Task, Task]:
    """A committed public and private task, each in every table that names a task."""
    dataset = await _publication(session, name="bench", seed="n", task_count=2)
    public = await _member(session, dataset, ordinal=0, seed="n")
    private = await _member(
        session,
        dataset,
        ordinal=1,
        seed="n",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    # `_member` names an app no component binds, which only a real commit refuses.
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
        .values(app_identities=[])
    )
    await _describe_task(session, public)
    await _describe_task(session, private)
    await session.commit()
    return public, private


async def _heard_after(writer, heard, statement: str, *args: object) -> bool:
    """Whether committing *statement* sends a notice, after earlier commits land."""
    await asyncio.sleep(0.2)
    heard.clear()
    await writer.execute(statement, *args)
    await asyncio.sleep(0.2)
    return bool(heard)


@pytest.mark.parametrize("table", _NO_TASK_TO_CHECK)
async def test_a_write_to_a_table_with_no_task_notifies(listen, table) -> None:
    """R14: a benchmark's own row names no task, so every write to one counts."""
    writer, heard = listen
    assert await _heard_after(writer, heard, f"DELETE FROM {table} WHERE false")


@pytest.mark.parametrize(
    "table", ("tasks", *_NAMING_A_TASK, "custom_benchmarks", "custom_benchmark_tasks")
)
async def test_emptying_a_source_table_notifies(listen, table) -> None:
    """A truncate has no rows to check, so it always counts."""
    writer, heard = listen
    assert await _heard_after(writer, heard, f"TRUNCATE {table} CASCADE")


@pytest.mark.parametrize(("table", "write"), _ROW_WRITES)
async def test_a_row_naming_a_public_task_notifies(listen, tasks, table, write) -> None:
    """R14: the index holds what this row says about a public task."""
    writer, heard = listen
    public, _ = tasks
    statement = write.format(table=table)
    assert await _heard_after(writer, heard, statement, public.task_id)


@pytest.mark.parametrize(("table", "write"), _ROW_WRITES)
async def test_a_row_naming_a_private_task_stays_quiet(
    listen, tasks, table, write
) -> None:
    """A fork's labels or a generated task's origin cannot change the public index."""
    writer, heard = listen
    _, private = tasks
    statement = write.format(table=table)
    assert not await _heard_after(writer, heard, statement, private.task_id)


@pytest.mark.parametrize(
    ("visibility", "notifies"),
    [(TaskVisibility.BENCHMARK, True), (TaskVisibility.PRIVATE, False)],
)
async def test_a_new_task_notifies_only_when_public(
    session, users, listen, visibility, notifies
) -> None:
    """Production creates up to 269 private tasks a day, and none is in the index."""
    _, heard = listen
    await session.commit()
    await asyncio.sleep(0.2)
    heard.clear()
    task = await _lone_task(session, "new", visibility)
    await _describe_task(session, task)
    await session.commit()
    await asyncio.sleep(0.2)
    assert bool(heard) is notifies


async def test_a_write_to_a_searched_column_of_a_public_task_notifies(
    listen, tasks
) -> None:
    """A public task's searchable text changing reaches search."""
    writer, heard = listen
    public, _ = tasks
    statement = "UPDATE tasks SET summary = summary WHERE task_id = $1"
    assert await _heard_after(writer, heard, statement, public.task_id)


async def test_a_write_to_an_unsearched_column_stays_quiet(listen, tasks) -> None:
    """Bookkeeping on a public task row does not rebuild the index."""
    writer, heard = listen
    public, _ = tasks
    statement = "UPDATE tasks SET created_at = created_at WHERE task_id = $1"
    assert not await _heard_after(writer, heard, statement, public.task_id)


async def test_a_write_to_a_private_task_stays_quiet(listen, tasks) -> None:
    """A private task is not in the index, whatever column changes."""
    writer, heard = listen
    _, private = tasks
    statement = "UPDATE tasks SET summary = summary WHERE task_id = $1"
    assert not await _heard_after(writer, heard, statement, private.task_id)


async def test_alternating_private_and_shared_stays_quiet(listen, tasks) -> None:
    """The finding on PR 1694: an author's visibility toggle cannot start a build."""
    writer, heard = listen
    _, private = tasks
    for visibility in ("shared", "private"):
        statement = f"UPDATE tasks SET visibility = '{visibility}' WHERE task_id = $1"
        assert not await _heard_after(writer, heard, statement, private.task_id)


async def test_crossing_the_public_catalog_boundary_notifies(listen, tasks) -> None:
    """A task entering or leaving the public catalog changes what the index holds."""
    writer, heard = listen
    public, _ = tasks
    statement = "UPDATE tasks SET visibility = '{}' WHERE task_id = $1"
    for visibility in ("private", "benchmark"):
        assert await _heard_after(
            writer, heard, statement.format(visibility), public.task_id
        )


@pytest.mark.parametrize(
    ("visibility", "notifies"),
    [(TaskVisibility.BENCHMARK, True), (TaskVisibility.PRIVATE, False)],
)
async def test_deleting_a_task_notifies_only_when_public(
    session, users, listen, visibility, notifies
) -> None:
    """A delete reads the row it removed, since the row is gone at commit."""
    writer, heard = listen
    task = await _lone_task(session, "gone", visibility)
    await session.commit()
    statement = "DELETE FROM tasks WHERE task_id = $1"
    assert await _heard_after(writer, heard, statement, task.task_id) is notifies


@pytest.fixture
async def benchmarks(session, users) -> dict[str, tuple[object, Task]]:
    """A committed published and private Community benchmark, each with a member."""
    found = {}
    for kind, state in (("public", {}), ("private", {"visibility": "private"})):
        (member,) = await community(
            session, 1, name=f"{kind} picks", seed=kind, **state
        )
        await _classify(
            session,
            member,
            domain=TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0].key,
            capability=TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)[0].key,
        )
        benchmark_id = await session.scalar(
            sa.select(CustomBenchmarkTask.benchmark_id).where(
                CustomBenchmarkTask.task_id == member.task_id
            )
        )
        found[kind] = (benchmark_id, member)
    await session.commit()
    return found


_BENCHMARK_WRITES = {
    "name": "UPDATE custom_benchmarks SET name = name || '!' WHERE benchmark_id = $1",
    "archive": (
        "UPDATE custom_benchmarks SET archived_at = now() WHERE benchmark_id = $1"
    ),
    "delete start": (
        "UPDATE custom_benchmarks SET deletion_started_at = now()"
        " WHERE benchmark_id = $1"
    ),
    "delete": "DELETE FROM custom_benchmarks WHERE benchmark_id = $1",
    "member write": (
        "UPDATE custom_benchmark_tasks SET task_id = task_id WHERE benchmark_id = $1"
    ),
    "member removal": "DELETE FROM custom_benchmark_tasks WHERE benchmark_id = $1",
    "member insert": (
        "INSERT INTO custom_benchmark_tasks"
        " (benchmark_id, ordinal, task_id, task_digest)"
        " SELECT $1, 1, task_id, task_digest FROM custom_benchmark_tasks"
        " WHERE benchmark_id <> $1 LIMIT 1"
    ),
}


@pytest.mark.parametrize("write", _BENCHMARK_WRITES)
async def test_a_published_community_benchmarks_write_notifies(
    listen, benchmarks, write
) -> None:
    """Its label, members and liveness are what the builder searches."""
    writer, heard = listen
    benchmark_id, _ = benchmarks["public"]
    assert await _heard_after(writer, heard, _BENCHMARK_WRITES[write], benchmark_id)


async def test_a_published_benchmarks_description_stays_quiet(
    listen, benchmarks
) -> None:
    """The builder lists a Community description from its row; the index holds none."""
    writer, heard = listen
    benchmark_id, _ = benchmarks["public"]
    statement = (
        "UPDATE custom_benchmarks SET description = 'new' WHERE benchmark_id = $1"
    )
    assert not await _heard_after(writer, heard, statement, benchmark_id)


@pytest.mark.parametrize("write", _BENCHMARK_WRITES)
async def test_a_private_benchmarks_write_stays_quiet(
    listen, benchmarks, write
) -> None:
    """A private benchmark is not in the index, whatever changes on it."""
    writer, heard = listen
    benchmark_id, _ = benchmarks["private"]
    statement = _BENCHMARK_WRITES[write]
    assert not await _heard_after(writer, heard, statement, benchmark_id)


@pytest.mark.parametrize(
    ("kind", "statement"),
    [
        (
            "private",
            "UPDATE custom_benchmarks SET visibility = 'public', published_at = now()"
            " WHERE benchmark_id = $1",
        ),
        (
            "public",
            "UPDATE custom_benchmarks SET visibility = 'private', published_at = NULL"
            " WHERE benchmark_id = $1",
        ),
    ],
    ids=["publish", "unpublish"],
)
async def test_publishing_or_unpublishing_notifies(
    listen, benchmarks, kind, statement
) -> None:
    """A Community benchmark enters the builder on publish and leaves on unpublish."""
    writer, heard = listen
    benchmark_id, _ = benchmarks[kind]
    assert await _heard_after(writer, heard, statement, benchmark_id)


@pytest.mark.parametrize(("kind", "notifies"), [("public", True), ("private", False)])
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE tasks SET summary = summary WHERE task_id = $1",
        "UPDATE task_taxonomy_assignments SET task_id = task_id WHERE task_id = $1",
    ],
    ids=["task", "labels"],
)
async def test_a_member_change_notifies_only_in_a_published_benchmark(
    listen, benchmarks, kind, notifies, statement
) -> None:
    """A published member is indexed though its own row is private."""
    writer, heard = listen
    _, member = benchmarks[kind]
    assert await _heard_after(writer, heard, statement, member.task_id) is notifies
