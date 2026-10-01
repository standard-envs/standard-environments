"""`POST /forks`: runnable private copies at once, optionally into a benchmark."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.services.bundles import ingest_bundle
from ge_api.services.forks import _free_fork_name
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

FORKER = "dev-contributor"
STRANGER = "dev-reviewer"
NEW_BENCHMARK = {
    "name": "Tuning set",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def _parent(
    session, storage, tmp_path: Path, name: str, *, state=ReviewState.ACCEPTED
) -> Task:
    """An imported benchmark task, as `harbor-dataset import` leaves one."""
    principal = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(
            session,
            storage,
            principal,
            write_bundle(tmp_path / name, name=f"acme/{name}"),
            layered=True,
        )
    ).task
    task.state = state
    await session.flush()
    return task


async def _fork(client, task_ids, user=FORKER, **target):
    """POST /forks for these ids as `user`, with any target fields."""
    return await client.post(
        "/forks",
        json={"task_ids": [str(task_id) for task_id in task_ids], **target},
        headers=as_user(user),
    )


async def _task_count(session) -> int:
    """How many task rows exist."""
    return await session.scalar(sa.select(sa.func.count()).select_from(Task)) or 0


async def test_a_fork_is_private_runnable_and_under_the_forkers_org(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork is private, under the forker's org, and runnable at once."""
    parent = await _parent(session, bundle_storage, tmp_path, "widget")
    response = await _fork(client, [parent.task_id])
    assert response.status_code == 201, response.text
    (read,) = response.json()["forks"]
    assert response.json()["benchmark"] is None

    fork = await session.get(Task, read["task_id"])
    assert fork is not None
    await session.refresh(fork)
    assert fork.org == FORKER
    assert fork.name == "widget-fork"
    assert fork.contributor_id == FORKER
    assert fork.visibility is TaskVisibility.PRIVATE
    assert fork.forked_from_digest == parent.digest
    # Both the AWS Batch and the approved-source checks in services/sandbox.py
    # read exactly this: a fork of an accepted task must be accepted too.
    assert fork.state is ReviewState.ACCEPTED


async def test_a_fork_of_a_parent_mid_review_starts_as_draft(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Only an accepted parent's fork is accepted; one mid-review starts as draft."""
    for state in (
        ReviewState.VALIDATED,
        ReviewState.SUBMITTED,
        ReviewState.IN_REVIEW,
        ReviewState.CHANGES_REQUESTED,
        ReviewState.REJECTED,
    ):
        parent = await _parent(
            session, bundle_storage, tmp_path, f"mid-{state.value}", state=state
        )
        response = await _fork(client, [parent.task_id])
        assert response.status_code == 201, response.text
        fork = await session.get(Task, response.json()["forks"][0]["task_id"])
        assert fork is not None
        await session.refresh(fork)
        assert fork.state is ReviewState.DRAFT, state


async def test_a_fork_of_a_draft_parent_stays_draft(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A draft parent's fork stays draft."""
    parent = await _parent(
        session, bundle_storage, tmp_path, "rough", state=ReviewState.DRAFT
    )
    response = await _fork(client, [parent.task_id])
    fork = await session.get(Task, response.json()["forks"][0]["task_id"])
    assert fork is not None and fork.state is ReviewState.DRAFT


async def test_repeat_forks_take_the_next_free_name(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Forking the same parent again takes `-fork-2` and up."""
    parent = await _parent(session, bundle_storage, tmp_path, "widget")
    first = await _fork(client, [parent.task_id])
    second = await _fork(client, [parent.task_id])
    assert first.json()["forks"][0]["name"] == "widget-fork"
    assert second.json()["forks"][0]["name"] == "widget-fork-2"


async def test_a_chunk_can_create_a_benchmark_and_fill_it_in_order(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """One request can create a benchmark and append its forks in request order."""
    parents = [
        await _parent(session, bundle_storage, tmp_path, name)
        for name in ("alpha", "beta", "gamma")
    ]
    response = await _fork(
        client,
        [parent.task_id for parent in reversed(parents)],
        new_benchmark=NEW_BENCHMARK,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["benchmark"]["task_count"] == 3
    members = (
        await session.scalars(
            sa.select(CustomBenchmarkTask)
            .where(
                CustomBenchmarkTask.benchmark_id == body["benchmark"]["benchmark_id"]
            )
            .order_by(CustomBenchmarkTask.ordinal)
        )
    ).all()
    assert [str(member.task_id) for member in members] == [
        fork["task_id"] for fork in body["forks"]
    ]
    assert [fork["name"] for fork in body["forks"]] == [
        "gamma-fork",
        "beta-fork",
        "alpha-fork",
    ]

    more = await _fork(
        client,
        [parents[0].task_id],
        benchmark_id=body["benchmark"]["benchmark_id"],
    )
    assert more.json()["benchmark"]["task_count"] == 4


async def test_an_invisible_task_refuses_the_whole_chunk(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A task the caller cannot see refuses the request and writes nothing."""
    parent = await _parent(session, bundle_storage, tmp_path, "widget")
    before = await _task_count(session)
    response = await _fork(
        client, [parent.task_id, uuid4()], new_benchmark=NEW_BENCHMARK
    )
    assert response.status_code == 404
    assert await _task_count(session) == before
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(CustomBenchmark))
        == 0
    )


async def test_someone_elses_or_an_archived_benchmark_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Forking into another user's or an archived benchmark is refused."""
    parent = await _parent(session, bundle_storage, tmp_path, "widget")
    theirs = await client.post(
        "/custom-benchmarks", json=NEW_BENCHMARK, headers=as_user(STRANGER)
    )
    before = await _task_count(session)
    refused = await _fork(
        client, [parent.task_id], benchmark_id=theirs.json()["benchmark_id"]
    )
    assert refused.status_code == 404

    mine = await client.post(
        "/custom-benchmarks", json=NEW_BENCHMARK, headers=as_user(FORKER)
    )
    await client.post(
        f"/custom-benchmarks/{mine.json()['benchmark_id']}/archive",
        headers=as_user(FORKER),
    )
    archived = await _fork(
        client, [parent.task_id], benchmark_id=mine.json()["benchmark_id"]
    )
    assert archived.status_code == 409
    assert await _task_count(session) == before


async def test_a_chunk_is_capped_at_fifty(client, users) -> None:
    """A request names at most 50 tasks (422)."""
    response = await _fork(client, [uuid4() for _ in range(51)])
    assert response.status_code == 422


async def test_an_unforkable_parent_is_refused_by_name_and_nothing_is_written(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A parent with no [task] name is refused by id and leaves no rows."""
    good = await _parent(session, bundle_storage, tmp_path, "widget")
    legacy = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "legacy", name="acme/legacy"),
            layered=False,
        )
    ).task
    legacy.state = ReviewState.ACCEPTED
    await session.flush()
    before = await _task_count(session)

    refused = await _fork(client, [good.task_id, legacy.task_id])

    assert refused.status_code == 409, refused.text
    assert str(legacy.task_id) in refused.json()["detail"]
    assert await _task_count(session) == before


async def test_a_parent_name_outside_the_fork_charset_forks_under_a_slug(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: ingest takes any name after the slash, so a space or
    colon in it made every automatic fork name fail the identifier check."""
    parent = await _parent(session, bundle_storage, tmp_path, "my task: v2")
    response = await _fork(client, [parent.task_id])
    assert response.status_code == 201, response.text
    fork = await session.get(Task, response.json()["forks"][0]["task_id"])
    assert fork is not None
    await session.refresh(fork)
    assert fork.name == "my-task-v2-fork"


async def test_the_next_free_fork_name_costs_one_query(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: one query per occupied suffix let 999 held names
    turn a single-task fork into 999 round trips."""
    for suffix in ["-fork", *(f"-fork-{n}" for n in range(2, 6))]:
        await _parent(session, bundle_storage, tmp_path, f"widget{suffix}")
    statements: list[str] = []

    def count(conn, cursor, statement, *args) -> None:
        """Record each statement the engine sends."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        name = await _free_fork_name(session, "acme", "widget")
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    assert name == "widget-fork-6"
    assert len(statements) == 1


async def test_fork_names_run_past_a_thousand(session, users) -> None:
    """Code review, PR 575: candidates stopped at `-fork-999`, so with those held a
    free `-fork-1000` was refused though the principal set no fork quota."""
    session.add_all(
        Task(
            org="acme",
            name=f"widget{suffix}",
            version=1,
            digest="sha256:" + uuid4().hex + uuid4().hex,
            contributor_id=FORKER,
            title="Held",
        )
        for suffix in ["-fork", *(f"-fork-{n}" for n in range(2, 1000))]
    )
    await session.flush()

    assert await _free_fork_name(session, "acme", "widget") == "widget-fork-1000"


async def test_my_forks_list_by_lineage_whatever_their_visibility(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 576: listing forks as `visibility=private` lost a fork once
    its author shared it; lineage keeps it and leaves out my imported tasks."""
    parent = await _parent(session, bundle_storage, tmp_path, "widget")
    parent.provenance = TaskProvenance.BENCHMARK_REFERENCE
    parent.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    forked = await _fork(client, [parent.task_id])
    fork = await session.get(Task, forked.json()["forks"][0]["task_id"])
    assert fork is not None
    fork.visibility = TaskVisibility.SHARED
    await session.flush()

    listed = await client.get(
        "/tasks",
        params={
            "contributor_id": FORKER,
            "provenance": "benchmark_reference",
            "forked": "true",
        },
        headers=as_user(FORKER),
    )
    assert listed.status_code == 200, listed.text
    assert [item["task_id"] for item in listed.json()["items"]] == [str(fork.task_id)]
