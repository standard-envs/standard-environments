"""A fork's task read names its origin version and the origin's newer accepted one."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task
from ge_api.services.bundles import ingest_bundle
from ge_api.services.custom_benchmarks import append_owned_tasks
from ge_api.services.fork_updates import behind_forks, has_behind_forks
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
    name: str = "acme/widget",
    pusher: str = OWNER,
) -> Task:
    """One version of *name* pushed by *pusher*, in the review state given."""
    write_bundle(root, name=name)
    if text is not None:
        (root / "instruction.md").write_text(f"{text}\n")
    task = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=pusher, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task
    task.state = state
    await session.flush()
    return task


async def _fork_into_benchmark(
    client, origin: Task, name: str = "Tuning set", user: str = FORKER
) -> tuple[str, str]:
    """*user* forks *origin* into a new benchmark *name*; returns the fork's and the
    benchmark's ids."""
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(origin.task_id)],
            "new_benchmark": {**NEW_BENCHMARK, "name": name},
        },
        headers=as_user(user),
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


# Review finding shown invalid: FORKER pushes each source so it can open and fork it;
# who else may read an origin is `visible_to`'s rule, which the unreadable-origin test
# below checks for another reader and an admin.
@pytest.mark.parametrize(
    "source_state", [ReviewState.DRAFT, ReviewState.IN_REVIEW, ReviewState.REJECTED]
)
async def test_a_fork_of_a_nonaccepted_source_still_names_it(
    session, client, users, bundle_storage, tmp_path: Path, source_state
) -> None:
    """A fork names its source version in any review state, and a newer accepted
    version still makes it behind."""
    source = await _origin_version(
        session, bundle_storage, tmp_path / "v1", state=source_state, pusher=FORKER
    )
    fork_id, benchmark_id = await _fork_into_benchmark(client, source)
    current = await _origin_everywhere(client, fork_id, benchmark_id)
    await _origin_version(
        session, bundle_storage, tmp_path / "v2", text="second", pusher=FORKER
    )

    behind = await _origin_everywhere(client, fork_id, benchmark_id)
    assert current == [{"version": 1, "latest_version": None, "can_update": False}] * 4
    assert behind == [{"version": 1, "latest_version": 2, "can_update": True}] * 4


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
    # The followed origin (`fork_catchups`) is read in that same statement.
    fork_reads = [s for s in statements if "fork_origin" in s or "fork_catchups" in s]
    assert len(fork_reads) == 1
    assert [read.fork_origin and read.fork_origin.model_dump() for read in reads] == [
        {"version": 1, "latest_version": None, "can_update": False}
    ] * 2


async def _fork_all(client, origins: list[Task]) -> tuple[list[dict], str]:
    """FORKER forks every origin into one new benchmark; returns the forks' reads, in
    *origins* order, and the benchmark's id."""
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(origin.task_id) for origin in origins],
            "new_benchmark": NEW_BENCHMARK,
        },
        headers=as_user(FORKER),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body["forks"], body["benchmark"]["benchmark_id"]


def _behind(fork: dict) -> dict:
    """The row behind-forks lists for *fork*, behind its origin's v1 by v2."""
    return {
        "task_id": fork["task_id"],
        "org": fork["org"],
        "name": fork["name"],
        "from_version": 1,
        "to_version": 2,
    }


async def test_behind_forks_lists_the_readers_members_an_update_would_move(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Members behind a newer accepted origin version are listed in member order; a
    newer draft is not, and an Update takes its member off the list."""
    origins = [
        await _origin_version(
            session, bundle_storage, tmp_path / f"{line}1", name=f"acme/{line}"
        )
        for line in ("widget", "gadget", "sprocket")
    ]
    forks, benchmark_id = await _fork_all(client, origins)
    reader = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    plain = (
        await ingest_bundle(
            session,
            bundle_storage,
            reader,
            write_bundle(tmp_path / "plain", name=f"{FORKER}/plain"),
            layered=True,
        )
    ).task
    await append_owned_tasks(
        session, reader, UUID(benchmark_id), [(plain.task_id, plain.digest)]
    )
    await _origin_version(session, bundle_storage, tmp_path / "w2", text="two")
    await _origin_version(
        session,
        bundle_storage,
        tmp_path / "g2",
        text="two",
        state=ReviewState.DRAFT,
        name="acme/gadget",
    )
    await _origin_version(
        session, bundle_storage, tmp_path / "s2", text="two", name="acme/sprocket"
    )
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks"
    revision = (await _read(client, f"/custom-benchmarks/{benchmark_id}"))["updated_at"]

    assert await _read(client, path) == {
        "items": [_behind(forks[0]), _behind(forks[2])],
        "next_cursor": None,
        "revision": revision,
    }
    assert await _read(client, path, limit=1) == {
        "items": [_behind(forks[0])],
        "next_cursor": 0,
        "revision": revision,
    }
    assert await _read(client, path, limit=1, cursor=0) == {
        "items": [],
        "next_cursor": 1,
        "revision": revision,
    }
    assert await _read(client, path, limit=1, cursor=1) == {
        "items": [_behind(forks[2])],
        "next_cursor": None,
        "revision": revision,
    }
    updated = await client.post(
        f"/forks/{forks[0]['task_id']}/update",
        json={"to_version": 2},
        headers=as_user(FORKER),
    )
    assert updated.status_code == 201, updated.text
    revision = (await _read(client, f"/custom-benchmarks/{benchmark_id}"))["updated_at"]
    assert await _read(client, path) == {
        "items": [_behind(forks[2])],
        "next_cursor": None,
        "revision": revision,
    }


async def test_behind_forks_lists_only_the_readers_own_forks_of_a_runnable_origin(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An admin who owns no member gets none, a newer version the reader cannot run or
    see is not listed, and a benchmark the reader cannot see is a 404."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    forks, benchmark_id = await _fork_all(client, [origin])
    newer = await _origin_version(session, bundle_storage, tmp_path / "v2", text="two")
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks"
    revision = (await _read(client, f"/custom-benchmarks/{benchmark_id}"))["updated_at"]
    assert await _read(client, path) == {
        "items": [_behind(forks[0])],
        "next_cursor": None,
        "revision": revision,
    }
    assert await _read(client, path, user=ADMIN) == {
        "items": [],
        "next_cursor": None,
        "revision": revision,
    }

    hidden = await client.patch(
        f"/tasks/{newer.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    assert await _read(client, path) == {
        "items": [],
        "next_cursor": None,
        "revision": revision,
    }
    unseen = await client.get(
        path, params={"cursor": 2**31 - 1}, headers=as_user(OWNER)
    )
    assert unseen.status_code == 404, unseen.text


async def test_behind_forks_asks_for_origins_once_however_many_members_are_behind(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """One behind member or three, listing them sends the same statements."""
    lines = ("widget", "gadget", "sprocket")
    origins = [
        await _origin_version(
            session, bundle_storage, tmp_path / f"{line}1", name=f"acme/{line}"
        )
        for line in lines
    ]
    _, benchmark_id = await _fork_all(client, origins)
    reader = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        """Record each statement the engine sends."""
        statements.append(statement)

    async def listed() -> int:
        """List the behind members with *statements* recording, and count them."""
        statements.clear()
        engine = session.bind.sync_engine
        sa.event.listen(engine, "before_cursor_execute", record)
        try:
            items, cursor, _revision = await behind_forks(
                session, reader, UUID(benchmark_id), limit=3, cursor=None
            )
            assert cursor is None
            return len(items)
        finally:
            sa.event.remove(engine, "before_cursor_execute", record)

    await _origin_version(session, bundle_storage, tmp_path / "w2", text="two")
    assert await listed() == 1
    one = list(statements)
    for line in lines[1:]:
        await _origin_version(
            session,
            bundle_storage,
            tmp_path / f"{line}2",
            text="two",
            name=f"acme/{line}",
        )
    assert await listed() == 3
    assert len(statements) == len(one)
    assert len([text for text in statements if "fork_origin" in text]) == 1


async def test_behind_forks_bounds_the_member_projection_and_origin_page(
    session, client, api_app, users, bundle_storage, tmp_path: Path
) -> None:
    """The configured list page size bounds projected candidates and origin lookups,
    with one extra candidate deciding whether another page exists."""
    from ge_api.deps import get_api_config
    from ge_api.settings import get_api_settings

    origins = [
        await _origin_version(
            session, bundle_storage, tmp_path / f"{line}1", name=f"acme/{line}"
        )
        for line in ("widget", "gadget", "sprocket")
    ]
    forks, benchmark_id = await _fork_all(client, origins)
    for line in ("widget", "gadget", "sprocket"):
        await _origin_version(
            session,
            bundle_storage,
            tmp_path / f"{line}2",
            name=f"acme/{line}",
            text="two",
        )
    settings = get_api_settings().model_copy(update={"max_page_size": 1})
    api_app.dependency_overrides[get_api_config] = lambda: settings
    statements: list[tuple[str, tuple]] = []

    def record(conn, cursor, statement, parameters, *args) -> None:
        """Record the SQL and its actual bind values."""
        statements.append((statement, parameters))

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        result = await _read(
            client, f"/custom-benchmarks/{benchmark_id}/behind-forks", limit=1000000
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    revision = (await _read(client, f"/custom-benchmarks/{benchmark_id}"))["updated_at"]
    assert result == {
        "items": [_behind(forks[0])],
        "next_cursor": 0,
        "revision": revision,
    }
    members = [
        (sql, parameters)
        for sql, parameters in statements
        if sql.startswith("WITH fork_candidates")
    ]
    assert len(members) == 1
    sql, parameters = members[0]
    limit = re.search(r"LIMIT \$(\d+)", sql)
    assert limit is not None and parameters[int(limit.group(1)) - 1] == 2
    assert "OFFSET" not in sql
    assert "SELECT custom_benchmarks.updated_at, fork_candidates.ordinal" in sql
    assert "LEFT OUTER JOIN fork_candidates" in sql
    assert "FOR UPDATE" not in sql
    projection = sql.partition("FROM")[0]
    assert "tasks.title" not in projection
    assert "custom_benchmark_tasks.task_digest" not in projection
    origin_queries = [
        parameters for sql, parameters in statements if "WITH fork_origin" in sql
    ]
    assert len(origin_queries) == 1
    parents = [
        value
        for value in origin_queries[0]
        if isinstance(value, list) and value and str(value[0]).startswith("sha256:")
    ]
    assert parents == [[origins[0].digest]]


@pytest.mark.parametrize("params", [{"limit": 0}, {"cursor": -1}, {"cursor": 2**31}])
async def test_behind_forks_validates_page_inputs(client, users, params) -> None:
    """Page sizes must be positive and ordinal cursors fit the database integer."""
    from uuid import uuid4

    response = await client.get(
        f"/custom-benchmarks/{uuid4()}/behind-forks",
        params=params,
        headers=as_user(FORKER),
    )
    assert response.status_code == 422


async def test_behind_pages_change_revision_when_members_reorder(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A reorder between pages changes revision even when it skips an unseen fork."""
    from ge_api.services.custom_benchmarks import set_member_order

    origins = [
        await _origin_version(
            session, bundle_storage, tmp_path / f"{line}1", name=f"acme/{line}"
        )
        for line in ("widget", "gadget")
    ]
    forks, benchmark_id = await _fork_all(client, origins)
    for line in ("widget", "gadget"):
        await _origin_version(
            session,
            bundle_storage,
            tmp_path / f"{line}2",
            name=f"acme/{line}",
            text="two",
        )
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks"
    first = await _read(client, path, limit=1)
    assert first["items"] == [_behind(forks[0])]
    ids = [UUID(fork["task_id"]) for fork in forks]
    await set_member_order(
        session,
        Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
        UUID(benchmark_id),
        list(reversed(ids)),
        ids,
    )
    second = await _read(client, path, limit=1, cursor=first["next_cursor"])
    assert second["items"] == [_behind(forks[0])]
    assert second["revision"] != first["revision"]
    empty = await _read(client, path, cursor=2**31 - 1)
    assert empty == {"items": [], "next_cursor": None, "revision": second["revision"]}


async def test_behind_summary_returns_only_one_boolean_and_checks_access(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A summary returns a SQL existence answer without projecting member rows."""
    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    _, benchmark_id = await _fork_all(client, [origin])
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks/summary"
    assert await _read(client, path) == {"has_updates": False}
    await _origin_version(session, bundle_storage, tmp_path / "v2", text="two")
    statements = []

    def record(conn, cursor, statement, *args) -> None:
        """Record the SQL sent by the summary."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        assert await has_behind_forks(
            session,
            Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
            UUID(benchmark_id),
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert len(statements) == 1
    assert await _read(client, path) == {"has_updates": True}
    queries = [sql for sql in statements if "fork_origin" in sql]
    assert len(queries) == 1
    assert "EXISTS" in queries[0]
    assert "tasks.title" not in queries[0]
    assert "LIMIT" not in queries[0]
    assert await _read(client, path, user=ADMIN) == {"has_updates": False}
    response = await client.get(path, headers=as_user(OWNER))
    assert response.status_code == 404


async def test_behind_summary_uses_the_latest_visible_accepted_runnable_origin(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An unrunnable latest origin blocks fallback; hidden parents block updates."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services.custom_benchmarks import (
        BenchmarkFields,
        create_custom_benchmark,
    )

    origin = await _origin_version(session, bundle_storage, tmp_path / "v1")
    _, benchmark_id = await _fork_all(client, [origin])
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks"

    async def check(expected: bool) -> None:
        """The summary and the list apply the same update eligibility."""
        assert await _read(client, f"{path}/summary") == {"has_updates": expected}
        assert bool((await _read(client, path))["items"]) is expected

    await _origin_version(session, bundle_storage, tmp_path / "v2", text="two")
    await check(True)
    latest = await _origin_version(
        session,
        bundle_storage,
        tmp_path / "v3",
        text="three",
        state=ReviewState.IN_REVIEW,
    )
    await check(True)
    latest.state = ReviewState.ACCEPTED
    await session.flush()
    hidden = await client.patch(
        f"/tasks/{latest.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    await check(True)
    shared = await create_custom_benchmark(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        BenchmarkFields(
            name="Shared latest origin",
            description="",
            domain_keys=("software_computing",),
            capability_keys=("coding_software_maintenance",),
            environment_keys=(),
            tags=(),
        ),
        [(latest.task_id, latest.digest)],
    )
    grant = CustomBenchmarkShare(
        benchmark_id=shared.benchmark_id,
        user_id=FORKER,
        can_edit=False,
        granted_by=OWNER,
    )
    session.add(grant)
    await session.flush()
    await check(False)
    grant.can_edit = True
    await session.flush()
    await check(True)
    hidden = await client.patch(
        f"/tasks/{origin.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    await check(False)
