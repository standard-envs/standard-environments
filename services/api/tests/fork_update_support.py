"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from fork_origin_support import (
    FORKER,
    NEW_BENCHMARK,
    OWNER,
    _fork_into_benchmark,
)

from ge_api.db.tables import (
    CustomBenchmarkTask,
    Task,
    User,
)
from ge_api.services.authoring import manifest_entries_at
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role

DOCKERFILE = "environment/Dockerfile"
FIXED_DOCKERFILE = (SHARED_TASK_BUNDLE_DIR / DOCKERFILE).read_text() + "RUN true\n"


def _path(fork_id: str) -> str:
    """The Update route for one fork."""
    return f"/forks/{fork_id}/update"


async def _origin(
    session,
    storage,
    root: Path,
    files: dict[str, str] | None = None,
    executable: tuple[str, ...] = (),
) -> Task:
    """One accepted version of `acme/widget` pushed by OWNER, with *files* written over
    the corpus bundle and the *executable* paths given mode 0755."""
    write_bundle(root, name="acme/widget")
    for path, content in (files or {}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    for path in executable:
        (root / path).chmod(0o755)
    task = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task
    task.state = ReviewState.ACCEPTED
    await session.flush()
    return task


async def _edit(
    client, task_id: str, path: str, content: str, user: str = FORKER
) -> dict:
    """*user* opens the task's draft and writes *content* at *path*, without saving."""
    opened = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(user))
    assert opened.status_code == 200, opened.text
    draft = opened.json()
    written = await client.put(
        f"/drafts/{draft['draft_id']}/files/{path}",
        json={
            "content": content,
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(user),
    )
    assert written.status_code == 200, written.text
    return written.json()


async def _save(client, draft: dict, user: str = FORKER) -> str:
    """*user* saves *draft* as the fork's next private version; returns its id."""
    saved = await client.post(
        f"/drafts/{draft['draft_id']}/versions",
        json={"expected_revision_id": draft["current"]["revision_id"]},
        headers=as_user(user),
    )
    assert saved.status_code == 201, saved.text
    return saved.json()["task_id"]


async def _update(client, fork_id: str, user: str = FORKER, **body):
    """POST an Update of *fork_id* as *user*, to origin v2 unless *body* names one."""
    return await client.post(
        _path(fork_id), json={"to_version": 2, **body}, headers=as_user(user)
    )


async def _files(session, storage, task_id: UUID | str) -> dict[str, str]:
    """Each file of a version, by path, as the digest its manifest stores."""
    task = await session.get(Task, UUID(str(task_id)))
    assert task is not None and task.archive_digest is not None
    return {
        entry.path: entry.digest
        for entry in await manifest_entries_at(storage, task.archive_digest)
        if not entry.directory
    }


async def _line_versions(session, fork_id: str) -> int:
    """How many versions the fork's line holds, so a refusal can show it wrote none."""
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    return await session.scalar(
        sa.select(sa.func.count())
        .select_from(Task)
        .where(Task.org == fork.org, Task.name == fork.name)
    )


async def _behind(session, client, storage, root: Path) -> tuple[str, str, Task, Task]:
    """A fork of origin v1, behind an accepted v2 that changes the Dockerfile; returns
    the fork, its benchmark and both origin versions."""
    origin = await _origin(session, storage, root / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    newer = await _origin(session, storage, root / "v2", {DOCKERFILE: FIXED_DOCKERFILE})
    return fork_id, benchmark_id, origin, newer


async def _open_by_view_grant_only(session, client, newer: Task) -> None:
    """OWNER makes *newer* private and opens it to FORKER only through a benchmark
    View grant, which lets FORKER read it but not run it."""
    hidden = await client.patch(
        f"/tasks/{newer.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    created = await client.post(
        "/custom-benchmarks", json=NEW_BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = UUID(created.json()["benchmark_id"])
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=0,
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await session.execute(
        sa.update(User).where(User.user_id == FORKER).values(email="forker@example.com")
    )
    await session.flush()
    view = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "forker@example.com", "can_edit": False},
    )
    assert view.status_code == 204, view.text
