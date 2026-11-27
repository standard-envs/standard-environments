"""A returned fork's runs count on the Library benchmark its parent belongs to."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from test_custom_benchmarks_api import _create, _versions
from test_dataset_header_board import _header, _marks
from test_dataset_reads_api import (
    CURATOR,
    READER,
    STRANGER,
    _commit,
    _digest,
    _member,
    _publication,
    _run,
    _score,
)
from test_fork_origin import _fork_into_benchmark
from test_fork_update import DOCKERFILE, FIXED_DOCKERFILE, _origin, _update
from test_fork_update_catchup import _push
from test_fork_updates_edge_cases import _image

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetTask,
    CatalogApp,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    JobSubmission,
    RegistryComponent,
    ScoreRefreshQueue,
    Task,
    TaskEnvironmentImage,
    TaskRunReturn,
    Trial,
)
from ge_api.deps import get_session
from ge_api.services import analyze_stats, fork_run_returns
from ge_api.services.authoring import create_or_resume_fork_draft, write_draft_file
from ge_api.services.custom_benchmarks import archive_custom_benchmark
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.fork_run_returns import revalidate_returns
from ge_api.services.private_versions import save_private_version
from ge_api.services.run_visibility import (
    pinned_version_of,
    run_family,
    task_graded_counts,
)
from ge_api.services.task_deletion import Removed, mark_removed, remove_version
from ge_api.services.visibility import public_task_trial_clause, runnable_to
from ge_api.testing import as_user, drain_score_queue, seed_dev_users
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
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


async def test_a_returned_forks_run_counts_on_the_source_benchmark_until_undone(
    client, session, library
) -> None:
    """The run fills the parent's slot once returned, and leaves it on undo."""
    assert await _counted(session, library.dataset) == []

    returned = await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    assert returned.json()["parent_task_id"] == str(library.parent.task_id)
    assert returned.headers["cache-control"] == "private, no-store"
    assert await _counted(session, library.dataset) == [(library.parent.task_id, 1, 0)]

    undone = await client.delete(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert undone.status_code == 204, undone.text
    assert await _counted(session, library.dataset) == []


async def test_a_returned_forks_run_reaches_every_read_of_the_source_benchmark(
    client, session, library
) -> None:
    """The catalog count, the Runs list and both families' task counts all see it."""
    other = await _publication(session, name="other", seed="other", task_count=1)
    await _member(session, other, ordinal=0, seed="other")
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def scored_runs() -> dict[str, int]:
        """Each publication's scored-run count as a stranger reads it."""
        page = await client.get("/datasets", headers=as_user(STRANGER))
        assert page.status_code == 200, page.text
        return {row["name"]: row["scored_run_count"] for row in page.json()["items"]}

    async def listed_runs() -> list[str]:
        """The job ids a stranger's Runs list holds for the source benchmark."""
        page = await client.get(
            "/runs",
            params={"dataset_id": str(library.dataset)},
            headers=as_user(STRANGER),
        )
        assert page.status_code == 200, page.text
        return [row["job_id"] for row in page.json()["items"]]

    assert await scored_runs() == {"source": 0, "other": 0}
    assert await listed_runs() == []
    assert await task_graded_counts(session, reader, [library.parent]) == {}

    await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )

    assert await scored_runs() == {"source": 1, "other": 0}
    assert await listed_runs() == [str(library.trial.job_id)]
    family = (library.parent.org, library.parent.name)
    assert await task_graded_counts(session, reader, [library.parent]) == {
        family: (1, 1)
    }
    # The fork's own page keeps its runs too.
    assert await task_graded_counts(session, reader, [library.fork]) == {
        (library.fork.org, library.fork.name): (1, 1)
    }


async def test_a_returned_trial_is_readable_as_a_public_tasks_is(
    client, session, library
) -> None:
    """Returning opens the trial; its owner-only flag still holds it back."""
    public = sa.select(Trial.trial_id).where(public_task_trial_clause())
    assert (await session.scalars(public)).all() == []

    await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert (await session.scalars(public)).all() == [library.trial.trial_id]

    library.trial.owner_only = True
    await session.flush()
    assert (await session.scalars(public)).all() == []


async def test_a_returned_fork_goes_private_with_its_parent(
    client, session, library
) -> None:
    """An author who pulls the parent also pulls the fork's run from public view."""
    public = sa.select(Trial.trial_id).where(public_task_trial_clause())
    await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert (await session.scalars(public)).all() == [library.trial.trial_id]

    library.parent.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert (await session.scalars(public)).all() == []
    assert await _counted(session, library.dataset) == []


@pytest.mark.parametrize(("forked_version", "outdated"), [(1, 1), (2, 0)])
async def test_a_returned_fork_takes_its_parents_version(
    client, session, users, forked_version: int, outdated: int
) -> None:
    """A fork's own version is always 1, so "outdated" reads the version it copied."""
    dataset = await _publication(session, name="pins-v2", seed="v2", task_count=1)
    pinned = await _member(session, dataset, ordinal=0, seed="v2")
    pinned.version = 2
    older = Task(
        org=pinned.org,
        name=pinned.name,
        version=1,
        digest=_digest("older"),
        archive_digest=_digest("older-archive"),
        contributor_id=CURATOR,
        title=pinned.title,
        domain=pinned.domain,
        state=ReviewState.DRAFT,
        provenance=pinned.provenance,
    )
    older.visibility = TaskVisibility.BENCHMARK
    session.add(older)
    await session.flush()
    fork = await _fork(session, pinned if forked_version == 2 else older)
    await _scored(session, fork, seed="versioned")

    await client.post(f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR))

    assert await _counted(session, dataset) == [
        (pinned.task_id, forked_version, outdated)
    ]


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


async def test_returning_twice_keeps_the_first_record(
    client, session, library, monkeypatch
) -> None:
    """A retried return changes nothing, leaves one row and rebuilds no board."""
    url = f"/forks/{library.fork.task_id}/return-runs"
    first = await client.post(url, headers=as_user(CURATOR))
    await drain_score_queue(session)
    marked = _family_marks(monkeypatch)

    second = await client.post(url, headers=as_user(CURATOR))
    await drain_score_queue(session)

    assert second.status_code == 200, second.text
    assert second.json()["returned_at"] == first.json()["returned_at"]
    rows = (await session.scalars(sa.select(TaskRunReturn))).all()
    assert [row.returned_by for row in rows] == [CURATOR]
    assert (library.parent.org, library.parent.name) not in set().union(*marked)


async def test_deleting_a_returned_fork_refreshes_the_parents_boards(
    client, session, library, monkeypatch
) -> None:
    """The source benchmark stops showing a deleted fork's runs at the next rebuild."""
    parent = await _member(session, library.dataset, ordinal=1, seed="second")
    fork = await _fork(session, parent, seed="deleted")
    fork_id = fork.task_id
    await client.post(f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR))
    await drain_score_queue(session)
    assert await _queued(session, parent) == 0
    marked = _family_marks(monkeypatch)

    await remove_version(session, fork)

    # `remove_version` projects its queued family row itself, so the mark lands in
    # the call and no row waits for the commit.
    assert (parent.org, parent.name) in set().union(*marked)
    assert await _queued(session, parent) == 0
    assert await session.get(TaskRunReturn, fork_id) is None


async def test_deleting_a_returned_fork_in_a_batch_marks_the_parents_boards(
    client, session, library, monkeypatch
) -> None:
    """With a removed list, remove_version defers the parent's mark to mark_removed."""
    parent = await _member(session, library.dataset, ordinal=1, seed="second")
    fork = await _fork(session, parent, seed="deleted")
    fork_id = fork.task_id
    await client.post(f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR))
    await drain_score_queue(session)
    marked = _family_marks(monkeypatch)
    removed: list[Removed] = []

    await remove_version(session, fork, removed)
    assert (parent.org, parent.name) not in set().union(*marked)

    await mark_removed(session, removed)
    assert (parent.org, parent.name) in set().union(*marked)
    assert await _queued(session, parent) == 0
    assert await session.get(TaskRunReturn, fork_id) is None


async def test_a_return_and_its_undo_mark_the_parents_boards(
    client, session, library, monkeypatch
) -> None:
    """Each write queues the parent's family, so the source's stored boards rebuild."""
    marked = _family_marks(monkeypatch)
    family = {(library.parent.org, library.parent.name)}
    url = f"/forks/{library.fork.task_id}/return-runs"

    await client.post(url, headers=as_user(CURATOR))
    await drain_score_queue(session)
    assert family in marked

    marked.clear()
    await client.delete(url, headers=as_user(CURATOR))
    await drain_score_queue(session)
    assert family in marked


async def test_undoing_a_return_marks_the_parents_rounds_header(
    client, session, library
) -> None:
    """The undo removes runs the source's stored rounds show, so its header is owed."""
    url = f"/forks/{library.fork.task_id}/return-runs"
    await client.post(url, headers=as_user(CURATOR))
    await drain_score_queue(session)
    built = await _header(session, library.dataset)
    assert built is not None and library.trial.trial_id in built.trial_ids
    assert await _marks(session, library.dataset) == {}

    await client.delete(url, headers=as_user(CURATOR))
    await drain_score_queue(session, rebuild=False)

    assert await _marks(session, library.dataset, owed=True)


async def test_a_later_score_on_a_returned_fork_marks_the_parents_boards(
    client, session, library, monkeypatch
) -> None:
    """A run landing after the return reaches the source benchmark's stored boards."""
    await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    await drain_score_queue(session)
    marked: list[tuple[str, UUID]] = []
    original = analyze_stats.mark_model_settings_of

    async def spy(active: AsyncSession, kind: str, owners, *args, **kwargs):
        """Record each owner a family change marks, then mark them."""
        marked.extend((kind, owner_id) for owner_id in owners)
        return await original(active, kind, owners, *args, **kwargs)

    monkeypatch.setattr(analyze_stats, "mark_model_settings_of", spy)
    await _scored(session, library.fork, seed="after-return")

    assert ("dataset", library.dataset) in marked


async def test_the_run_lists_behind_a_count_show_a_returned_run(
    client, library
) -> None:
    """The batch read and the all-versions list agree with the parent's graded count."""
    job_id = str(library.trial.job_id)
    parent_id = str(library.parent.task_id)

    async def listed() -> tuple[list[str], list[str]]:
        """The job ids the batch read and the all-versions list hold for the parent."""
        batch = await client.post(
            "/runs/by-tasks",
            headers=as_user(STRANGER),
            json={"task_ids": [parent_id], "limit": 20},
        )
        assert batch.status_code == 200, batch.text
        versions = await client.get(
            "/runs",
            params={"task_id": parent_id, "all_versions": "true"},
            headers=as_user(STRANGER),
        )
        assert versions.status_code == 200, versions.text
        return (
            [row["job_id"] for row in batch.json()["tasks"][0]["items"]],
            [row["job_id"] for row in versions.json()["items"]],
        )

    assert await listed() == ([], [])
    url = f"/forks/{library.fork.task_id}/return-runs"
    await client.post(url, headers=as_user(CURATOR))
    assert await listed() == ([job_id], [job_id])
    await client.delete(url, headers=as_user(CURATOR))
    assert await listed() == ([], [])


async def test_only_an_unedited_fork_of_a_library_task_can_be_returned(
    client, session, library
) -> None:
    """A task that ran other files, or has no Library parent, is refused."""
    edited = await _fork(session, library.parent, seed="edited", version=2)
    private_parent = await _member(session, library.dataset, ordinal=1, seed="private")
    private_parent.visibility = TaskVisibility.PRIVATE
    await session.flush()
    fork_of_private = await _fork(session, private_parent, seed="of-private")

    for task, reason in (
        (library.parent, "not a fork"),
        (edited, "was edited"),
        (fork_of_private, "not a Library task"),
    ):
        answer = await client.post(
            f"/forks/{task.task_id}/return-runs", headers=as_user(CURATOR)
        )
        assert answer.status_code == 422, answer.text
        assert reason in answer.json()["detail"]
    assert (await session.scalars(sa.select(TaskRunReturn))).all() == []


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


async def test_a_fork_saved_from_a_draft_is_refused(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A fork draft's first save is also version 1, but its files were edited."""
    origin = await _library_origin(session, bundle_storage, tmp_path / "v1")
    forker = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    draft = (
        await create_or_resume_fork_draft(
            session, bundle_storage, forker, origin.task_id, name="widget-mine"
        )
    ).draft
    draft = await write_draft_file(
        session,
        bundle_storage,
        forker,
        draft.draft_id,
        "instruction.md",
        "Edited on the page.\n",
        expected_revision=draft.current_revision_id,
    )
    saved = await save_private_version(
        session,
        bundle_storage,
        forker,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
    )
    assert saved.version == 1

    answer = await _return(client, saved.task_id)

    assert answer.status_code == 422, answer.text
    assert "was edited" in answer.json()["detail"]


async def test_a_fork_updated_to_its_origins_files_is_returned_to_that_version(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """An Update that kept no edit leaves a version 2 holding only the newer Library
    version's files, so its runs count on that version."""
    origin = await _library_origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    newer = await _library_origin(
        session, bundle_storage, tmp_path / "v2", {DOCKERFILE: FIXED_DOCKERFILE}
    )
    updated = await _update(client, fork_id)
    assert updated.status_code == 201, updated.text
    assert updated.json()["version"] == 2

    answer = await _return(client, updated.json()["task_id"])

    assert answer.status_code == 200, answer.text
    assert answer.json()["parent_task_id"] == str(newer.task_id)


async def test_a_fork_keeping_a_pushed_edit_through_an_update_is_refused(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A push with no draft behind it still edits the files, and an Update that keeps
    it leaves the line with a repeated lineage."""
    origin = await _library_origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    pushed = await _push(
        session,
        bundle_storage,
        tmp_path / "push",
        fork.qualified_name,
        {"instruction.md": "Pushed from the command line.\n"},
    )
    await _library_origin(
        session, bundle_storage, tmp_path / "v2", {DOCKERFILE: FIXED_DOCKERFILE}
    )
    updated = await _update(client, str(pushed.task_id))
    assert updated.status_code == 201, updated.text
    assert updated.json()["version"] == 3

    answer = await _return(client, updated.json()["task_id"])

    assert answer.status_code == 422, answer.text
    assert "was edited" in answer.json()["detail"]


async def test_a_fork_caught_up_to_a_newer_version_is_not_returned_onto_its_lineage(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A pushed edit equal to the origin's v2 is caught up to it with no new version;
    with v1 deleted its files are v2's but its lineage names v1, so it is refused."""
    origin = await _library_origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    first = await session.get(Task, UUID(fork_id))
    assert first is not None
    same = {DOCKERFILE: FIXED_DOCKERFILE}
    pushed = await _push(
        session, bundle_storage, tmp_path / "push", first.qualified_name, same
    )
    await _library_origin(session, bundle_storage, tmp_path / "v2", same)
    caught = await _update(client, str(pushed.task_id))
    assert caught.status_code == 200, caught.text
    assert caught.json()["task_id"] == str(pushed.task_id)
    await remove_version(session, first)

    answer = await _return(client, str(pushed.task_id))

    assert answer.status_code == 422, answer.text
    assert "was edited" in answer.json()["detail"]
    assert (await session.scalars(sa.select(TaskRunReturn))).all() == []


@pytest.mark.parametrize(
    ("fork_binds", "parent_binds", "lanes", "status"),
    [
        pytest.param(("old",), ("old",), (), 200, id="both pin the same digest"),
        pytest.param((), (), (), 200, id="both follow the newest"),
        pytest.param(("newest",), (), (), 422, id="fork pins what the parent follows"),
        pytest.param(("old",), (), (), 422, id="fork pins another digest"),
        pytest.param(("old", "newest"), (), (), 422, id="fork ref bound twice"),
        pytest.param(
            ("newest",), (), ("gcpbatch",), 422, id="pinned fork with only a Batch run"
        ),
        pytest.param(
            (), (), ("gcpbatch", "docker", "gke"), 200, id="no pins, runs on every lane"
        ),
    ],
)
async def test_an_updated_fork_is_returned_only_when_it_binds_images_as_its_parent(
    client,
    session,
    users,
    bundle_storage,
    tmp_path,
    fork_binds,
    parent_binds,
    lanes,
    status,
) -> None:
    """An Update keeps the fork's own image binding where the newer version binds none;
    equal digests today are not enough, since a later publication moves only one."""
    origin = await _library_origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    python = await _image(session, "python:3.12-slim", "1")
    old = await _image(session, "debian:12-slim", "2")
    old.resolved_at = datetime(2026, 1, 1, tzinfo=UTC)
    newest = await _image(session, "debian:12-slim", "3")
    newest.resolved_at = datetime(2026, 6, 1, tzinfo=UTC)
    newer = await _library_origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {DOCKERFILE: "FROM python:3.12-slim\nFROM debian:12-slim\n"},
    )
    pins = {"old": old, "newest": newest}
    session.add_all(
        TaskEnvironmentImage(task_id=task_id, image_id=image.image_id)
        for task_id, binds in (
            (UUID(fork_id), fork_binds),
            (newer.task_id, parent_binds),
        )
        for image in [python, *(pins[pin] for pin in binds)]
    )
    await session.flush()
    updated = await _update(client, fork_id)
    assert updated.status_code == 201, updated.text
    fork = await session.get(Task, UUID(updated.json()["task_id"]))
    assert fork is not None
    for lane in lanes:
        (await _run(session, fork, status=RunStatus.SUCCEEDED)).environment = lane
    await session.flush()

    answer = await _return(client, updated.json()["task_id"])

    assert answer.status_code == status, answer.text
    if status == 200:
        assert answer.json()["parent_task_id"] == str(newer.task_id)
    else:
        assert "images" in answer.json()["detail"]
        assert (await session.scalars(sa.select(TaskRunReturn))).all() == []


@pytest.mark.parametrize("named", ["fork", "parent"])
@pytest.mark.parametrize(
    ("parent_links", "fork_links", "kept"),
    [
        pytest.param("", "", True, id="neither bound"),
        pytest.param("a", "a", True, id="the same row"),
        pytest.param("ab", "ba", True, id="the same rows in another order"),
        pytest.param("a", "ab", False, id="the fork has another"),
        pytest.param("ab", "a", False, id="the parent has another"),
        pytest.param("a", "c", False, id="the same reference on another row"),
        pytest.param("", "a", False, id="only the fork is bound"),
        pytest.param("a", "", False, id="only the parent is bound"),
    ],
)
async def test_revalidating_drops_a_return_only_when_its_tasks_bind_different_images(
    session, users, named, parent_links, fork_links, kept
) -> None:
    """A return naming the task goes exactly when its fork and parent are bound to
    different image rows, and then its family is queued for a rebuild."""
    dataset = await _publication(session, name="source", seed="source", task_count=1)
    parent = await _member(session, dataset, ordinal=0, seed="source")
    fork = await _fork(session, parent)
    rows = {
        "a": await _image(session, "python:3.12-slim", "1"),
        "b": await _image(session, "debian:12-slim", "2"),
        "c": await _image(session, "python:3.12-slim", "3"),
    }
    for task, keys in ((parent, parent_links), (fork, fork_links)):
        session.add_all(
            TaskEnvironmentImage(task_id=task.task_id, image_id=rows[key].image_id)
            for key in keys
        )
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )
    await session.flush()
    await session.execute(sa.delete(ScoreRefreshQueue))

    assert await revalidate_returns(session, [uuid4()]) == set()
    named_task = fork if named == "fork" else parent
    removed = await revalidate_returns(session, [named_task.task_id])
    await session.flush()

    assert removed == (set() if kept else {fork.task_id})
    held = await session.scalar(sa.select(sa.func.count()).select_from(TaskRunReturn))
    assert held == (1 if kept else 0)
    assert await _queued(session, parent) == (0 if kept else 1)


async def test_reading_a_family_stays_on_the_family_indexes(session) -> None:
    """Both arms reach a pinned family by index, so no read scans all of `tasks`."""
    for planner_method in ("seqscan", "hashjoin", "mergejoin"):
        await session.execute(sa.text(f"SET LOCAL enable_{planner_method} = off"))
    ran = run_family("ran")
    pinned = aliased(Task)
    statement = (
        sa.select(ran.c.task_id)
        .select_from(pinned)
        .join(ran, pinned_version_of(ran.c, pinned))
        .where(pinned.task_id == uuid4())
    )
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = "\n".join((await session.scalars(sa.text(f"EXPLAIN {compiled}"))).all())
    assert "Seq Scan" not in plan
    assert "ix_task_run_returns_parent_family" in plan


async def test_a_returned_forks_task_page_opens_only_while_it_is_returned(
    client, session, library
) -> None:
    """A returned run's "Open task" link works for any account; no one can run it."""
    page = f"/tasks/{library.fork.task_id}"
    assert (await client.get(page, headers=as_user(STRANGER))).status_code == 404

    url = f"/forks/{library.fork.task_id}/return-runs"
    await client.post(url, headers=as_user(CURATOR))
    opened = await client.get(page, headers=as_user(STRANGER))
    assert opened.status_code == 200, opened.text
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    runnable = await session.scalar(
        sa.select(Task.task_id).where(
            Task.task_id == library.fork.task_id, runnable_to(stranger)
        )
    )
    assert runnable is None

    await client.delete(url, headers=as_user(CURATOR))
    assert (await client.get(page, headers=as_user(STRANGER))).status_code == 404


async def test_returning_needs_an_admin_and_a_real_task(client, library) -> None:
    """A contributor is refused; an admin naming no task gets a 404."""
    url = f"/forks/{library.fork.task_id}/return-runs"
    assert (await client.post(url, headers=as_user(READER))).status_code == 403
    assert (await client.delete(url, headers=as_user(READER))).status_code == 403
    missing = await client.post(
        f"/forks/{uuid4()}/return-runs", headers=as_user(CURATOR)
    )
    assert missing.status_code == 404, missing.text


async def test_a_submitter_keeps_seeing_their_own_run_once_returned(
    client, session, library
) -> None:
    """Returning widens who reads a run and takes it from nobody."""
    await client.post(
        f"/forks/{library.fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    job = await session.get(JobSubmission, library.trial.job_id)
    assert job is not None and job.submitted_by == READER
    page = await client.get(
        "/runs",
        params={"dataset_id": str(library.dataset)},
        headers=as_user(READER),
    )
    assert [row["job_id"] for row in page.json()["items"]] == [str(job.job_id)]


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


async def test_an_admin_dropping_an_unedited_fork_returns_its_runs(
    client, session, library
) -> None:
    """An admin's removal of an unedited fork counts its runs on its Library parent,
    as the return button does."""
    fork_id, parent_id = library.fork.task_id, library.parent.task_id
    returned = await _drop_members(client, session, CURATOR, library.fork)

    assert returned == [fork_id]
    assert await _counted(session, library.dataset) == [(parent_id, 1, 0)]


async def test_a_private_benchmarks_dropped_fork_keeps_its_runs(
    client, session, library
) -> None:
    """A return publishes the fork and its runs, so an admin's edit on a private
    benchmark returns nothing; that admin asks on the fork's own return route."""
    returned = await _drop_members(
        client, session, CURATOR, library.fork, published=False
    )

    assert returned == []
    assert await _counted(session, library.dataset) == []


@pytest.mark.parametrize("closing", ["archive", "deletion"])
async def test_a_benchmark_closed_after_the_save_keeps_the_dropped_fork_unreturned(
    client, committed, monkeypatch, closing
) -> None:
    """A benchmark closed after the save and before the gate reads it keeps the fork's
    runs unreturned; a save on a closed benchmark answers 409 before the gate runs."""
    factory, fork = committed.factory, committed.fork
    benchmark_id = await _published_with(client, fork)
    real_return_removed_forks = fork_run_returns.return_removed_forks

    async def close_then_return(session, principal, storage, benchmark, task_ids):
        """Close the benchmark on its own committed session, as production does, then
        run the real return, whose gate read now finds it closed."""
        async with factory() as closer:
            if closing == "archive":
                await archive_custom_benchmark(closer, principal, benchmark)
            else:
                await closer.execute(
                    sa.update(CustomBenchmark)
                    .where(CustomBenchmark.benchmark_id == benchmark)
                    .values(deletion_started_at=datetime.now(UTC))
                )
            await closer.commit()
        await real_return_removed_forks(
            session, principal, storage, benchmark, task_ids
        )

    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.return_removed_forks", close_then_return
    )
    saved = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [], "expected_task_ids": [str(fork.task_id)]},
        headers=as_user(CURATOR),
    )

    assert saved.status_code == 200, saved.text
    async with factory() as fresh:
        returned = list(await fresh.scalars(sa.select(TaskRunReturn.fork_task_id)))
        counted = await _counted(fresh, committed.dataset)
    assert returned == []
    assert counted == []
    # The fixture's run counts once the production return admits it, so the empty
    # count above is not empty by construction.
    admitted = await client.post(
        f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert admitted.status_code == 200, admitted.text
    async with factory() as fresh:
        counted_after_return = await _counted(fresh, committed.dataset)
    assert counted_after_return == [(committed.parent.task_id, 1, 0)]


async def test_an_edited_fork_dropped_with_an_unedited_one_keeps_its_runs(
    client, session, library
) -> None:
    """The edited fork keeps its runs, the unedited one beside it returns, and the
    saved edit still answers 200."""
    edited = await _fork(session, library.parent, seed="edited", version=2)
    fork_id, parent_id = library.fork.task_id, library.parent.task_id

    returned = await _drop_members(client, session, CURATOR, library.fork, edited)

    assert returned == [fork_id]
    assert await _counted(session, library.dataset) == [(parent_id, 1, 0)]


async def test_a_dropped_fork_whose_return_fails_leaves_the_others_returned(
    client, session, library, monkeypatch
) -> None:
    """A return that errors keeps that fork's runs, the saved edit still answers 200,
    and the other dropped fork returns."""
    # Forks return in task id order: the broken one, with the lowest id, goes first.
    broken = await _fork(
        session, library.parent, seed="broken", version=2, task_id=UUID(int=1)
    )
    assert broken.task_id < library.fork.task_id
    broken_id, fork_id = broken.task_id, library.fork.task_id
    real = fork_run_returns.unedited_forks

    async def flaky(session, principal, storage, task_ids):
        """The storage read timing out for the broken fork alone."""
        if broken_id in task_ids:
            raise TimeoutError("storage read timed out")
        return await real(session, principal, storage, task_ids)

    monkeypatch.setattr(fork_run_returns, "unedited_forks", flaky)

    returned = await _drop_members(client, session, CURATOR, library.fork, broken)

    assert returned == [fork_id]


async def test_a_dropped_fork_whose_recheck_fails_is_logged_as_returned(
    client, session, library, monkeypatch, caplog
) -> None:
    """A failure after the return row commits leaves the fork returned, and the log
    says so; the saved edit still answers 200."""

    async def failing(session, task_ids):
        """The image recheck's database read timing out."""
        raise TimeoutError("database read timed out")

    monkeypatch.setattr(fork_run_returns, "revalidate_returns", failing)
    caplog.set_level("INFO", logger="ge_api.services.fork_run_returns")
    fork_id = library.fork.task_id

    returned = await _drop_members(client, session, CURATOR, library.fork)

    assert returned == [fork_id]
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ge_api.services.fork_run_returns"
    ]
    assert logged == [
        f"dropped fork {fork_id} stays returned after an error; "
        "the fork's next image repair rechecks it"
    ]


async def test_a_dropped_fork_whose_state_read_fails_is_logged_as_unknown(
    client, session, library, monkeypatch, caplog
) -> None:
    """A return that errors and then cannot read its state is logged as unknown, and
    the other dropped fork still returns."""
    # Forks return in task id order: the broken one, with the lowest id, goes first.
    broken = await _fork(
        session, library.parent, seed="unread", version=2, task_id=UUID(int=1)
    )
    assert broken.task_id < library.fork.task_id
    broken_id, fork_id = broken.task_id, library.fork.task_id
    real = fork_run_returns.unedited_forks
    real_get = AsyncSession.get
    unread = [False]

    async def flaky(session, principal, storage, task_ids):
        """The broken fork's storage read times out, and its next state read fails."""
        if broken_id in task_ids:
            unread[0] = True
            raise TimeoutError("storage read timed out")
        return await real(session, principal, storage, task_ids)

    async def unreadable_once(self, entity, *args, **kwargs):
        """The database refusing the first read of a return's state after it fails."""
        if entity is TaskRunReturn and unread[0]:
            unread[0] = False
            raise RuntimeError("database connection lost")
        return await real_get(self, entity, *args, **kwargs)

    monkeypatch.setattr(fork_run_returns, "unedited_forks", flaky)
    monkeypatch.setattr(AsyncSession, "get", unreadable_once)
    caplog.set_level("INFO", logger="ge_api.services.fork_run_returns")

    returned = await _drop_members(client, session, CURATOR, library.fork, broken)

    assert returned == [fork_id]
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ge_api.services.fork_run_returns"
    ]
    assert logged == [
        f"dropped fork {broken_id}: its return state could not be read",
        f"dropped fork {broken_id} kept or lost its runs after an error; "
        "its return state is unknown",
    ]


async def test_a_state_read_that_fails_in_the_database_does_not_skip_the_next_fork(
    client, session, library, monkeypatch
) -> None:
    """A state read that hits a database error aborts its transaction; the next dropped
    fork still returns, and the saved edit still answers 200."""
    # Forks return in task id order: the broken one, with the lowest id, goes first.
    broken = await _fork(
        session, library.parent, seed="aborted", version=2, task_id=UUID(int=1)
    )
    assert broken.task_id < library.fork.task_id
    broken_id, fork_id = broken.task_id, library.fork.task_id
    parent_id = library.parent.task_id
    real = fork_run_returns.unedited_forks
    real_get = AsyncSession.get

    async def flaky(session, principal, storage, task_ids):
        """The broken fork's storage read times out, so its return fails."""
        if broken_id in task_ids:
            raise TimeoutError("storage read timed out")
        return await real(session, principal, storage, task_ids)

    async def aborting_get(self, entity, *args, **kwargs):
        """The broken fork's state read fails inside the database, aborting the
        transaction the way a real statement error does."""
        if entity is TaskRunReturn and args[:1] == (broken_id,):
            await self.execute(sa.text("select 1 / 0"))
        return await real_get(self, entity, *args, **kwargs)

    monkeypatch.setattr(fork_run_returns, "unedited_forks", flaky)
    monkeypatch.setattr(AsyncSession, "get", aborting_get)

    returned = await _drop_members(client, session, CURATOR, library.fork, broken)

    assert returned == [fork_id]
    assert await _counted(session, library.dataset) == [(parent_id, 1, 0)]


async def test_a_contributors_removal_keeps_its_runs_when_an_admin_publishes_first(
    client, session, library, users, monkeypatch, bundle_storage, tmp_path
) -> None:
    """A contributor's removal from a private benchmark keeps its runs, even when an
    admin publishes the benchmark after the member save and before the gate reads it."""
    real = fork_run_returns.return_removed_forks
    admin = users["admin"]

    async def publish_then_return(session, principal, storage, benchmark_id, task_ids):
        """The publish route's column values, committed after the member save."""
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .values(
                visibility="public",
                published_at=datetime.now(UTC),
                published_by=admin,
            )
        )
        await session.commit()
        return await real(session, principal, storage, benchmark_id, task_ids)

    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.return_removed_forks", publish_then_return
    )

    parent = await _ingested_member(
        session, library.dataset, bundle_storage, tmp_path / "library", ordinal=1
    )
    parent_id = parent.task_id
    created = await client.post(
        "/forks", json={"task_ids": [str(parent_id)]}, headers=as_user(READER)
    )
    assert created.status_code == 201, created.text
    fork = created.json()["forks"][0]
    fork_task = await session.get(Task, UUID(fork["task_id"]))
    await _scored(session, fork_task, seed="contributor-fork")
    benchmark_id = (await _create(client, user=READER))["benchmark_id"]
    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": fork["task_id"], "digest": fork["digest"]}]},
        headers=as_user(READER),
    )
    assert appended.status_code == 200, appended.text

    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [], "expected_task_ids": [fork["task_id"]]},
        headers=as_user(READER),
    )
    assert dropped.status_code == 200, dropped.text
    assert await _counted(session, library.dataset) == []
    returned = list(await session.scalars(sa.select(TaskRunReturn.fork_task_id)))
    assert returned == []


async def test_a_partial_save_by_an_admin_returns_only_the_dropped_fork(
    client, session, library
) -> None:
    """An admin's save that keeps one fork of a published benchmark and drops another
    returns the dropped fork's runs and leaves the kept fork where it is."""
    kept = library.fork
    dropped = await _fork(session, library.parent, seed="dropped", name="source-fork-b")
    kept_id, dropped_id = kept.task_id, dropped.task_id
    await _scored(session, dropped, seed="dropped-run")
    benchmark_id = await _published_with(client, kept, dropped)

    saved = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(kept_id)],
            "expected_task_ids": [str(kept_id), str(dropped_id)],
        },
        headers=as_user(CURATOR),
    )
    assert saved.status_code == 200, saved.text
    returned = list(await session.scalars(sa.select(TaskRunReturn.fork_task_id)))
    assert returned == [dropped_id]
    assert await _counted(session, library.dataset) == [(library.parent.task_id, 1, 0)]


# Ascending, these three are FORK_B, OWNED, FORK_A; a set of them iterates FORK_A,
# OWNED, FORK_B, so a log that skips the sort fails the exact list.
FORK_A_ID = UUID(int=(1 << 120) + 2)
OWNED_ID = UUID(int=(1 << 119) + 5)
FORK_B_ID = UUID(int=(1 << 118) + 7)


async def test_a_failing_gate_query_keeps_the_save_and_the_runs_unreturned(
    client, session, library, monkeypatch, caplog
) -> None:
    """A publication check that raises leaves the admin's saved edit at 200, the three
    dropped tasks unreturned, and the log says the benchmark kept their runs."""
    parent = library.parent
    fork_a = await _fork(
        session, parent, seed="fork-a", name="source-fork-a", task_id=FORK_A_ID
    )
    owned = await _owned_task(session, parent, task_id=OWNED_ID, name="owned-task")
    fork_b = await _fork(
        session, parent, seed="fork-b", name="source-fork-b", task_id=FORK_B_ID
    )
    benchmark_id = await _published_with(client, fork_a, owned, fork_b)

    def broken_check():
        """The publication query failing before any return."""
        raise RuntimeError("database read timed out")

    monkeypatch.setattr(fork_run_returns, "public_benchmark", broken_check)
    caplog.set_level("INFO", logger="ge_api.services.fork_run_returns")

    saved = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [],
            "expected_task_ids": [str(FORK_A_ID), str(OWNED_ID), str(FORK_B_ID)],
        },
        headers=as_user(CURATOR),
    )

    assert saved.status_code == 200, saved.text
    left = await session.scalars(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
        )
    )
    assert list(left) == []
    assert list(await session.scalars(sa.select(TaskRunReturn.fork_task_id))) == []
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ge_api.services.fork_run_returns"
    ]
    assert logged == [
        f"dropped tasks of benchmark {UUID(benchmark_id)} kept their runs "
        "(the publication check or fork lookup failed, so forks among them are "
        "unknown): "
        f"{FORK_B_ID}, {OWNED_ID}, {FORK_A_ID}"
    ]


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


async def test_a_dropped_connection_at_the_gate_still_saves_the_admin_edit(
    client, committed, monkeypatch
) -> None:
    """The request's connection dies after its member edit commits and before the gate
    read: the save still answers 200, and a fresh session reads the edit stored."""
    factory, fork = committed.factory, committed.fork
    benchmark_id = await _published_with(client, fork)
    real_return_removed_forks = fork_run_returns.return_removed_forks
    terminated: list[bool] = []

    async def drop_then_return(session, principal, storage, benchmark, task_ids):
        """Terminate this request's backend from a second connection, then run the real
        return, whose gate read finds the connection gone."""
        pid = await session.scalar(sa.select(sa.func.pg_backend_pid()))
        async with factory() as other:
            terminated.append(
                await other.scalar(sa.select(sa.func.pg_terminate_backend(pid, 5000)))
            )
        await real_return_removed_forks(
            session, principal, storage, benchmark, task_ids
        )

    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.return_removed_forks", drop_then_return
    )

    saved = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [], "expected_task_ids": [str(fork.task_id)]},
        headers=as_user(CURATOR),
    )

    assert terminated == [True]
    assert saved.status_code == 200, saved.text
    async with factory() as fresh:
        left = list(
            await fresh.scalars(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
                )
            )
        )
        returned = list(await fresh.scalars(sa.select(TaskRunReturn.fork_task_id)))
    assert left == []
    assert returned == []


async def test_a_failed_check_whose_rollback_also_fails_still_saves_the_admin_edit(
    api_app, client, committed, monkeypatch
) -> None:
    """The gate read raises and so does the rollback after it: the save still answers
    200, the member edit stays stored, and nothing is returned."""
    factory, fork = committed.factory, committed.fork
    benchmark_id = await _published_with(client, fork)
    real_return_removed_forks = fork_run_returns.return_removed_forks

    def broken_check():
        """The gate's publication query fails before it reaches the database."""
        raise RuntimeError("database read timed out")

    async def broken_rollback():
        """The rollback after the failed check fails too."""
        raise RuntimeError("database connection lost")

    async def fail_then_return(session, principal, storage, benchmark, task_ids):
        """Make this request's rollback raise, then run the real return."""
        monkeypatch.setattr(session, "rollback", broken_rollback)
        await real_return_removed_forks(
            session, principal, storage, benchmark, task_ids
        )

    monkeypatch.setattr(fork_run_returns, "public_benchmark", broken_check)
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.return_removed_forks", fail_then_return
    )
    # Errors come back as a status, so a failed save fails at the 200 assertion.
    answering = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=answering, base_url="http://testserver"
    ) as http:
        saved = await http.put(
            f"/custom-benchmarks/{benchmark_id}/tasks",
            json={"task_ids": [], "expected_task_ids": [str(fork.task_id)]},
            headers=as_user(CURATOR),
        )

    assert saved.status_code == 200, saved.text
    async with factory() as fresh:
        left = list(
            await fresh.scalars(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
                )
            )
        )
        returned = list(await fresh.scalars(sa.select(TaskRunReturn.fork_task_id)))
    assert left == []
    assert returned == []


async def test_a_refused_drop_of_a_returned_fork_is_logged_as_still_returned(
    client, session, library, caplog
) -> None:
    """A fork returned earlier whose images now differ is refused on its drop. Its row
    survives, and the log says it stays returned, not that it kept its runs."""
    fork_id = library.fork.task_id
    first = await client.post(f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR))
    assert first.status_code == 200, first.text
    benchmark_id = await _published_with(client, library.fork)
    image = await _image(session, "debian:12-slim", "9")
    session.add(TaskEnvironmentImage(task_id=fork_id, image_id=image.image_id))
    await session.flush()
    caplog.set_level("INFO", logger="ge_api.services.fork_run_returns")

    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [], "expected_task_ids": [str(fork_id)]},
        headers=as_user(CURATOR),
    )
    assert dropped.status_code == 200, dropped.text

    kept = list(await session.scalars(sa.select(TaskRunReturn.fork_task_id)))
    assert kept == [fork_id]
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ge_api.services.fork_run_returns"
    ]
    assert logged == [
        f"dropped fork {fork_id} stays returned after an error; "
        "the fork's next image repair rechecks it"
    ]
