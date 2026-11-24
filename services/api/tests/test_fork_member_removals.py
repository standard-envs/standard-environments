"""An admin's member edit returns each dropped fork's runs, or keeps them.

The cases here cover `return_removed_forks`, which runs after the member edit
commits: a refusal, an error, a stale return and the cleanup of one.
"""

from __future__ import annotations

from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_dataset_reads_api import CURATOR, READER
from test_fork_run_returns import _counted, _fork, _image, _library

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskEnvironmentImage,
    TaskRunReturn,
)
from ge_api.services import fork_run_returns
from ge_api.testing import as_user


@pytest.fixture
async def library(session, users):
    """The Library benchmark, its fork and its scored run, from the return tests."""
    return await _library(session, users)


async def _listing(session, owner: str, name: str, *members: Task) -> UUID:
    """*owner*'s committed benchmark *name* listing *members* in order."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=name,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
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
    return benchmark.benchmark_id


async def _drop_members(client, session, owner: str, *members: Task) -> list[UUID]:
    """Save an empty member list over *owner*'s benchmark of *members*; the forks
    returned afterwards."""
    benchmark_id = await _listing(session, owner, "Holds forks", *members)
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


async def test_an_admin_dropping_an_unedited_fork_returns_its_runs(
    client, session, library
) -> None:
    """An admin's removal of an unedited fork counts its runs on its Library parent, as
    the return button does."""
    returned = await _drop_members(client, session, CURATOR, library.fork)

    assert returned == [library.fork.task_id]
    assert await _counted(session, library.dataset) == [(library.parent.task_id, 1, 0)]


async def test_a_dropped_fork_that_cannot_be_returned_keeps_its_runs(
    client, session, library
) -> None:
    """An edited fork's runs stay where they ran, and its removal still saves."""
    edited = await _fork(session, library.parent, seed="edited", version=2)

    assert await _drop_members(client, session, CURATOR, edited) == []


async def test_a_dropped_fork_another_benchmark_still_lists_keeps_its_runs(
    client, session, library
) -> None:
    """A fork still listed elsewhere has not left, so its runs stay its own and a board
    listing it beside its parent never counts them twice."""
    await _listing(session, CURATOR, "Still holds the fork", library.fork)

    assert await _drop_members(client, session, CURATOR, library.fork) == []
    assert await _counted(session, library.dataset) == []


async def test_a_dropped_fork_whose_return_fails_leaves_the_others_returned(
    client, session, library, monkeypatch
) -> None:
    """A return that errors past the checks keeps that fork's runs, the saved edit still
    answers 200, and the other dropped forks return."""
    # Forks return in task id order, so the broken one fails before the other returns.
    broken = await _fork(
        session, library.parent, seed="broken", version=2, task_id=UUID(int=1)
    )
    broken_id, fork_id = broken.task_id, library.fork.task_id
    assert broken_id < fork_id
    real = fork_run_returns.unedited_forks

    async def flaky(session, principal, storage, task_ids):
        """The storage read timing out for the broken fork alone."""
        if broken_id in task_ids:
            raise TimeoutError("storage read timed out")
        return await real(session, principal, storage, task_ids)

    monkeypatch.setattr(fork_run_returns, "unedited_forks", flaky)

    assert await _drop_members(client, session, CURATOR, library.fork, broken) == [
        fork_id
    ]


async def test_a_dropped_fork_whose_recheck_fails_is_logged_as_returned(
    client, session, library, monkeypatch, caplog
) -> None:
    """An error after the return row commits leaves the fork returned, and the log says
    so rather than that it kept its runs; the saved edit still answers 200."""

    async def failing(session, task_ids):
        """The image recheck's database read timing out."""
        raise TimeoutError("database read timed out")

    monkeypatch.setattr(fork_run_returns, "revalidate_returns", failing)
    caplog.set_level("INFO", logger=fork_run_returns.logger.name)

    returned = await _drop_members(client, session, CURATOR, library.fork)

    assert returned == [library.fork.task_id]
    logged = [
        r.getMessage() for r in caplog.records if r.name == fork_run_returns.logger.name
    ]
    assert logged == [
        f"dropped fork {library.fork.task_id} stays returned after an error; "
        "its next return or re-import rechecks its images"
    ]


async def test_a_dropped_fork_whose_status_read_fails_still_lets_the_others_return(
    client, session, library, monkeypatch, caplog
) -> None:
    """A status read that fails too is logged as unknown, and the saved edit answers 200
    with the forks after it returned."""
    broken = await _fork(
        session,
        library.parent,
        seed="broken",
        task_id=UUID(int=2),
        name=f"{library.parent.name}-broken-fork",
    )
    later = await _fork(
        session,
        library.parent,
        seed="later",
        task_id=UUID(int=3),
        name=f"{library.parent.name}-later-fork",
    )
    broken_id, later_id = broken.task_id, later.task_id
    real_revalidate, real_get = (
        fork_run_returns.revalidate_returns,
        AsyncSession.get,
    )

    async def failing(session, task_ids):
        """The image recheck's database read timing out for the broken fork."""
        if broken_id in set(task_ids):
            raise TimeoutError("database read timed out")
        return await real_revalidate(session, task_ids)

    async def unreadable(self, entity, ident, **kwargs):
        """The failed fork's status read timing out too."""
        if entity is TaskRunReturn and ident == broken_id:
            raise TimeoutError("database read timed out")
        return await real_get(self, entity, ident, **kwargs)

    monkeypatch.setattr(fork_run_returns, "revalidate_returns", failing)
    monkeypatch.setattr(AsyncSession, "get", unreadable)
    caplog.set_level("INFO", logger=fork_run_returns.logger.name)

    assert later_id in await _drop_members(client, session, CURATOR, broken, later)
    logged = [
        r.getMessage() for r in caplog.records if r.name == fork_run_returns.logger.name
    ]
    assert logged == [
        f"dropped fork {broken_id} kept or regained its runs after an error; "
        "its status read failed too: database read timed out"
    ]


async def test_dropping_a_fork_whose_images_changed_drops_its_stale_return(
    client, session, library
) -> None:
    """A re-import that changed one side's bindings and stopped before its recheck
    leaves a stale return; the drop removes it and the edit still answers 200."""
    fork_id = library.fork.task_id
    url = f"/forks/{fork_id}/return-runs"
    returned = await client.post(url, headers=as_user(CURATOR))
    assert returned.status_code == 200, returned.text
    image = await _image(session, "python:3.12-slim", "1")
    session.add(
        TaskEnvironmentImage(task_id=library.parent.task_id, image_id=image.image_id)
    )
    await session.commit()

    assert await _drop_members(client, session, CURATOR, library.fork) == []
    assert await session.get(TaskRunReturn, fork_id) is None


async def test_a_refused_drop_whose_cleanup_fails_still_returns_the_later_fork(
    client, session, library, monkeypatch, caplog
) -> None:
    """A stale-row cleanup that fails is logged, and the forks after it still return."""
    refused = await _fork(
        session,
        library.parent,
        seed="refused",
        task_id=UUID(int=5),
        name=f"{library.parent.name}-refused-fork",
    )
    later = await _fork(
        session,
        library.parent,
        seed="later",
        task_id=UUID(int=6),
        name=f"{library.parent.name}-later-fork",
    )
    refused_id, later_id = refused.task_id, later.task_id
    returned = await client.post(
        f"/forks/{refused_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    image = await _image(session, "python:3.12-slim", "1")
    session.add_all(
        TaskEnvironmentImage(task_id=task_id, image_id=image.image_id)
        for task_id in (library.parent.task_id, later_id)
    )
    await session.commit()
    real = fork_run_returns.revalidate_returns

    async def failing(session, task_ids):
        """The stale-row cleanup timing out for the refused fork alone."""
        if refused_id in set(task_ids):
            raise TimeoutError("database read timed out")
        return await real(session, task_ids)

    monkeypatch.setattr(fork_run_returns, "revalidate_returns", failing)
    caplog.set_level("INFO", logger=fork_run_returns.logger.name)

    assert later_id in await _drop_members(client, session, CURATOR, refused, later)
    logged = [
        r.getMessage() for r in caplog.records if r.name == fork_run_returns.logger.name
    ]
    assert logged[0] == (
        f"dropped fork {refused_id} kept its runs; its stale return was not "
        "rechecked: database read timed out"
    )


async def test_a_contributor_dropping_their_fork_keeps_its_runs(
    client, session, library
) -> None:
    """Returning runs is an admin's call, so a contributor's removal leaves them."""
    library.fork.org = library.fork.contributor_id = READER
    await session.commit()

    assert await _drop_members(client, session, READER, library.fork) == []
