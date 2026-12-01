"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmarks_api_support import _create, _versions
from dataset_reads_api_support import (
    CURATOR,
    _commit,
    _digest,
    _member,
    _publication,
    _run,
    _score,
)
from fork_update_support import _origin
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetTask,
    CatalogApp,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    RegistryComponent,
    ScoreRefreshQueue,
    Task,
    TaskRunReturn,
    Trial,
)
from ge_api.deps import get_session
from ge_api.services import analyze_stats
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.testing import as_user, drain_score_queue, seed_dev_users
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def _fork(
    session: AsyncSession,
    parent: Task,
    *,
    seed: str = "fork",
    version: int = 1,
    digest: str | None = None,
    name: str | None = None,
    task_id: UUID | None = None,
) -> Task:
    """A fork as `fork_task` writes it: the owner's private `<parent>-fork`, version 1,
    with the parent's digest as lineage and the parent's provenance."""
    fork = Task(
        org=CURATOR,
        name=name or f"{parent.name}-fork",
        version=version,
        digest=digest or _digest(seed),
        archive_digest=_digest(f"{seed}-archive"),
        contributor_id=CURATOR,
        title=parent.title,
        domain=parent.domain,
        state=ReviewState.DRAFT,
        provenance=parent.provenance,
        forked_from_digest=parent.digest,
    )
    fork.visibility = TaskVisibility.PRIVATE
    if task_id is not None:
        fork.task_id = task_id
    session.add(fork)
    await session.flush()
    return fork


async def _owned_task(
    session: AsyncSession, parent: Task, *, task_id: UUID, name: str
) -> Task:
    """A private task the admin owns that no fork came from, with the id asked for,
    so a test can control the order its ids take in a set."""
    task = Task(
        org=CURATOR,
        name=name,
        version=1,
        digest=_digest(name),
        archive_digest=_digest(f"{name}-archive"),
        contributor_id=CURATOR,
        title=parent.title,
        domain=parent.domain,
        state=ReviewState.DRAFT,
        provenance=parent.provenance,
    )
    task.visibility = TaskVisibility.PRIVATE
    task.task_id = task_id
    session.add(task)
    await session.flush()
    return task


async def _scored(session: AsyncSession, task: Task, *, seed: str) -> Trial:
    """One graded, eligible trial of *task*, launched by a contributor, projected."""
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    trial = await _score(session, job, task, seed=seed, config_version="1.0.0")
    await drain_score_queue(session)
    return trial


async def _queued(session: AsyncSession, task: Task) -> int:
    """How many score-refresh rows wait on *task*'s family."""
    rows = await session.scalars(
        sa.select(ScoreRefreshQueue.queue_id).where(
            ScoreRefreshQueue.task_org == task.org,
            ScoreRefreshQueue.task_name == task.name,
        )
    )
    return len(rows.all())


async def _counted(session: AsyncSession, dataset: UUID) -> list[tuple[UUID, int, int]]:
    """The slot, version and outdated flag of each trial in the dataset's rounds."""
    eligible = eligible_round_trials(community_scope(dataset))
    rows = await session.execute(
        sa.select(eligible.c.task_id, eligible.c.task_version, eligible.c.is_outdated)
    )
    return [tuple(row) for row in rows.all()]


@pytest.fixture
async def library(session: AsyncSession, users) -> SimpleNamespace:
    """A Library benchmark, a fork of its one task, and a scored run on the fork."""
    dataset = await _publication(session, name="source", seed="source", task_count=1)
    parent = await _member(session, dataset, ordinal=0, seed="source")
    fork = await _fork(session, parent)
    trial = await _scored(session, fork, seed="on-fork")
    return SimpleNamespace(dataset=dataset, parent=parent, fork=fork, trial=trial)


def _family_marks(monkeypatch) -> list[set[tuple[str, str]]]:
    """Every family set a score-queue drain marks from now on."""
    marked: list[set[tuple[str, str]]] = []
    original = analyze_stats.mark_family_boards

    async def spy(active: AsyncSession, families, *args, **kwargs):
        """Record the families a drain marks, then mark them."""
        marked.append(set(families))
        return await original(active, families, *args, **kwargs)

    monkeypatch.setattr(analyze_stats, "mark_family_boards", spy)
    return marked


async def _return(client, task_id) -> httpx.Response:
    """The admin's request to count *task_id*'s runs on its Library parent."""
    return await client.post(f"/forks/{task_id}/return-runs", headers=as_user(CURATOR))


async def _library_origin(session, storage, root, files=None) -> Task:
    """A version of the Library task `acme/widget` with *files* over the corpus."""
    task = await _origin(session, storage, root, files)
    task.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    return task


async def _ingested_member(session, dataset: UUID, storage, root, ordinal: int) -> Task:
    """A Library task ingested from a real bundle and pinned to *dataset* at *ordinal*,
    so POST /forks can open its stored bundle; task_count follows the pins."""
    task = await _library_origin(session, storage, root)
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset,
            ordinal=ordinal,
            source_task_id=f"upstream-ingested-{ordinal}",
            harbor_name=f"harbor/ingested-{ordinal}",
            bundle_path=f"tasks/ingested/{ordinal}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(f"ingested-{ordinal}"),
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2,
            dimensions=["correctness"],
            app_identities=["app-ingested"],
        )
    )
    await session.flush()
    pins = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
    )
    declared = await session.get(Dataset, dataset)
    declared.task_count = pins
    await session.flush()
    return task


async def _drop_members(
    client, session, owner: str, *members: Task, published: bool = True
) -> list[UUID]:
    """Save an empty member list over *owner*'s benchmark of *members* through the
    members route; the forks returned afterwards. Only a published one can return."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name="Holds forks",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        visibility="public" if published else "private",
        published_at=datetime.now(UTC) if published else None,
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=ordinal,
            task_id=task.task_id,
            task_digest=task.digest,
        )
        for ordinal, task in enumerate(members)
    )
    await session.commit()
    # The save's refused or failed return rolls the shared session back, which
    # expires this object, so its id is read before the save.
    benchmark_id = benchmark.benchmark_id
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [],
            "expected_task_ids": [str(task.task_id) for task in members],
        },
        headers=as_user(owner),
    )
    assert dropped.status_code == 200, dropped.text
    left = await session.scalars(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        )
    )
    assert list(left) == []
    return list(await session.scalars(sa.select(TaskRunReturn.fork_task_id)))


async def _published_with(client, *forks: Task) -> str:
    """An admin's benchmark holding *forks*, made and published over the API; returns
    its id."""
    benchmark_id = (await _create(client, user=CURATOR))["benchmark_id"]
    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": _versions(forks)},
        headers=as_user(CURATOR),
    )
    assert appended.status_code == 200, appended.text
    published = await client.post(
        f"/custom-benchmarks/{benchmark_id}/publish", headers=as_user(CURATOR)
    )
    assert published.status_code == 200, published.text
    return benchmark_id


# Ascending, these three are FORK_B, OWNED, FORK_A; a set of them iterates FORK_A,
# OWNED, FORK_B, so a log that skips the sort fails the exact list.
FORK_A_ID = UUID(int=(1 << 120) + 2)
OWNED_ID = UUID(int=(1 << 119) + 5)
FORK_B_ID = UUID(int=(1 << 118) + 7)


@pytest.fixture
async def committed(isolated_engine, api_app) -> AsyncIterator[SimpleNamespace]:
    """A Library benchmark's fork, committed on an isolated database, with every request
    given the production commit boundary so a dropped connection really ends it."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )

    async def committed_request() -> AsyncIterator[AsyncSession]:
        """Commit each request's work, or roll it back, as production does."""
        async with factory() as request:
            try:
                yield request
                await request.commit()
            except BaseException:
                await request.rollback()
                raise

    api_app.dependency_overrides[get_session] = committed_request
    api_app.state.sessionmaker = factory
    async with factory() as seed:
        await seed_dev_users(seed)
        dataset = await _publication(seed, name="source", seed="source", task_count=1)
        parent = await _member(seed, dataset, ordinal=0, seed="source")
        app = CatalogApp(
            slug="source",
            name="Source",
            version="1.0.0",
            source_repo_url="https://example.invalid/source",
            source_commit=_commit("source"),
            license="Apache-2.0",
            transport=McpTransport.STDIO,
            command="source-mcp",
            review_state=SecurityReviewState.APPROVED,
            submitted_by=CURATOR,
        )
        seed.add(app)
        await seed.flush()
        component = RegistryComponent(
            kind=ComponentKind.CATALOG_APP,
            org="harbor",
            name="source",
            version="1.0.0",
            digest=_digest("source-component"),
            publisher_id=CURATOR,
            app_id=app.app_id,
            review_state=SecurityReviewState.APPROVED,
        )
        seed.add(component)
        await seed.flush()
        seed.add(
            CanonicalDatasetComponent(
                dataset_id=dataset,
                app_identity="app-source",
                app_slug="source",
                app_version="1.0.0",
                component_id=component.component_id,
                component_digest=component.digest,
                layer_manifest_digest=_digest("source-layers"),
            )
        )
        await seed.flush()
        fork = await _fork(seed, parent)
        await _scored(seed, fork, seed="fork-run")
        await seed.commit()
    yield SimpleNamespace(factory=factory, fork=fork, dataset=dataset, parent=parent)
