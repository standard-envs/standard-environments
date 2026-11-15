"""A fork's task read names its origin version and the origin's newer accepted one."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import Task
from ge_api.services.bundles import ingest_bundle
from ge_api.services.task_reads import task_reads
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role

OWNER = "dev-reviewer"
FORKER = "dev-contributor"
ADMIN = "dev-admin"
NEW_BENCHMARK = {
    "name": "Tuning set",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def _origin_version(
    session,
    storage,
    root: Path,
    *,
    text: str | None = None,
    state: ReviewState = ReviewState.ACCEPTED,
) -> Task:
    """One version of `acme/widget` pushed by OWNER, in the review state given."""
    write_bundle(root, name="acme/widget")
    if text is not None:
        (root / "instruction.md").write_text(f"{text}\n")
    task = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task
    task.state = state
    await session.flush()
    return task


async def _fork_into_benchmark(
    client, origin: Task, name: str = "Tuning set"
) -> tuple[str, str]:
    """FORKER forks *origin* into a new benchmark *name*; returns the fork's and the
    benchmark's ids."""
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(origin.task_id)],
            "new_benchmark": {**NEW_BENCHMARK, "name": name},
        },
        headers=as_user(FORKER),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body["forks"][0]["task_id"], body["benchmark"]["benchmark_id"]


async def _read(client, path: str, user: str = FORKER, **params) -> dict:
    """GET *path* as *user* and return the JSON body."""
    response = await client.get(path, params=params, headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()


async def _origin_everywhere(client, fork_id: str, benchmark_id: str) -> list:
    """`fork_origin` as the task page, task detail, benchmark and Forks list read it."""
    page = await _read(client, f"/tasks/{fork_id}/workspace")
    detail = await _read(client, f"/tasks/{fork_id}")
    members = await _read(client, f"/custom-benchmarks/{benchmark_id}/tasks")
    forks = await _read(client, "/tasks", contributor_id=FORKER, forked="true")
    return [
        page["task"]["fork_origin"],
        detail["fork_origin"],
        members["items"][0]["task"]["fork_origin"],
        forks["items"][0]["fork_origin"],
    ]


async def test_a_fork_behind_its_origin_names_both_versions_wherever_it_is_read(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The origin's newest accepted version counts; a newer draft does not."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    await _origin_version(session, bundle_storage, tmp_path / "v2", text="second")
    await _origin_version(
        session, bundle_storage, tmp_path / "v3", text="third", state=ReviewState.DRAFT
    )

    expected = {"version": 1, "latest_version": 2, "can_update": True}
    assert await _origin_everywhere(client, fork_id, benchmark_id) == [expected] * 4


async def test_a_fork_of_the_newest_accepted_version_is_current(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A newer version still in review leaves the fork current, and the origin itself
    is no fork, so it carries no origin."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    await _origin_version(
        session,
        bundle_storage,
        tmp_path / "v2",
        text="second",
        state=ReviewState.IN_REVIEW,
    )

    expected = {"version": 1, "latest_version": None, "can_update": False}
    assert await _origin_everywhere(client, fork_id, benchmark_id) == [expected] * 4
    assert (await _read(client, f"/tasks/{origin.task_id}"))["fork_origin"] is None


async def test_an_origin_version_the_reader_cannot_read_is_never_named(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The task pages' read rule applies to both versions: a private newer version is
    named only to a reader who may open it, and an unreadable origin names nothing."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    newer = await _origin_version(session, bundle_storage, tmp_path / "v2", text="two")
    hidden = await client.patch(
        f"/tasks/{newer.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text

    current = {"version": 1, "latest_version": None, "can_update": False}
    assert await _origin_everywhere(client, fork_id, benchmark_id) == [current] * 4
    admin_view = await _read(client, f"/tasks/{fork_id}", user=ADMIN)
    assert admin_view["fork_origin"] == {
        "version": 1,
        "latest_version": 2,
        "can_update": False,
    }

    hidden = await client.patch(
        f"/tasks/{origin.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    assert await _origin_everywhere(client, fork_id, benchmark_id) == [None] * 4


async def test_a_page_of_forks_asks_for_their_origins_once_and_others_never(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Forks share one origin query however many a page holds; a page of none sends
    none."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    first, _ = await _fork_into_benchmark(client, origin)
    second, _ = await _fork_into_benchmark(client, origin, "Second set")
    forks = list(
        await session.scalars(
            sa.select(Task).where(Task.task_id.in_([UUID(first), UUID(second)]))
        )
    )
    reader = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        """Record each statement the engine sends."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        await task_reads(session, [origin], principal=reader)
        assert not [text for text in statements if "fork_origin" in text]
        reads = await task_reads(session, forks, principal=reader)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert len([text for text in statements if "fork_origin" in text]) == 1
    assert [read.fork_origin and read.fork_origin.model_dump() for read in reads] == [
        {"version": 1, "latest_version": None, "can_update": False}
    ] * 2
