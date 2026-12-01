"""Every benchmark response projects the caller's current collection authority."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from custom_benchmarks_api_support import ADMIN, BODY, OWNER, STRANGER, _create

from ge_api.db.tables import CustomBenchmark
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user


@pytest.mark.parametrize("can_edit", [False, True])
async def test_shared_list_and_detail_have_same_capabilities(
    client, session, users, can_edit
):
    """A shared list carries the same Edit grant as its detail response."""
    created = await _create(client)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=UUID(created["benchmark_id"]),
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()
    listed = await client.get(
        "/custom-benchmarks?shared=true", headers=as_user(STRANGER)
    )
    detail = await client.get(
        f"/custom-benchmarks/{created['benchmark_id']}", headers=as_user(STRANGER)
    )
    for payload in [listed.json()["items"][0], detail.json()]:
        assert payload["can_edit"] is can_edit
        assert payload["can_share"] is False
    if can_edit:
        changed = await client.patch(
            f"/custom-benchmarks/{created['benchmark_id']}",
            headers=as_user(STRANGER),
            json=BODY,
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["can_edit"] is True
        assert changed.json()["can_share"] is False


@pytest.mark.parametrize("actor", [OWNER, ADMIN])
async def test_owner_admin_mutation_responses_preserve_capabilities(
    client, users, actor
):
    """Create, list, update, and archive consistently reflect live write authority."""
    created = await _create(client, user=actor)
    assert created["can_edit"] is True
    assert created["can_share"] is True
    listed = await client.get("/custom-benchmarks", headers=as_user(actor))
    assert listed.json()["items"][0]["can_edit"] is True
    assert listed.json()["items"][0]["can_share"] is True
    path = f"/custom-benchmarks/{created['benchmark_id']}"
    updated = await client.patch(path, headers=as_user(actor), json=BODY)
    assert updated.status_code == 200, updated.text
    assert updated.json()["can_edit"] is True
    assert updated.json()["can_share"] is True
    archived = await client.post(path + "/archive", headers=as_user(actor))
    assert archived.status_code == 200, archived.text
    assert archived.json()["can_edit"] is False
    assert archived.json()["can_share"] is True
    detail = await client.get(path, headers=as_user(actor))
    assert detail.json()["can_edit"] is False
    assert detail.json()["can_share"] is True


@pytest.mark.parametrize("actor", [OWNER, ADMIN, STRANGER])
async def test_deleting_benchmark_never_reports_editable(client, session, users, actor):
    """Admitted deletion closes writes even for an owner, admin, or shared editor."""
    created = await _create(client)
    benchmark = await session.get(CustomBenchmark, UUID(created["benchmark_id"]))
    benchmark.deletion_started_at = datetime.now(UTC)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    detail = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}", headers=as_user(actor)
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["can_edit"] is False
    assert detail.json()["can_share"] is (actor != STRANGER)


async def test_secondary_member_responses_keep_owner_capabilities(
    client, session, users
):
    """Append, reorder, and exact-match responses use the same capability serializer."""
    from custom_benchmarks_api_support import _benchmark_with_forks, _match, _runnable

    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    _runnable(tasks)
    await session.flush()
    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        headers=as_user(OWNER),
        json={"tasks": [{"task_id": str(tasks[0].task_id), "digest": tasks[0].digest}]},
    )
    assert appended.status_code == 200, appended.text
    ordered = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={
            "task_ids": [str(tasks[0].task_id)],
            "expected_task_ids": [str(tasks[0].task_id)],
        },
    )
    assert ordered.status_code == 200, ordered.text
    matched = await _match(client, tasks)
    for payload in [appended.json(), ordered.json(), matched]:
        assert payload["can_edit"] is True
        assert payload["can_share"] is True


async def test_shared_capability_projection_keeps_two_list_queries(
    client, session, users
):
    """Mixed grants are projected in the bounded page query, never queried per row."""
    import sqlalchemy as sa

    from ge_api.services.custom_benchmarks import list_owned
    from ge_core.ports.identity import Principal, Role

    for index in range(3):
        created = await _create(client, body={**BODY, "name": f"Shared {index}"})
        session.add(
            CustomBenchmarkShare(
                benchmark_id=UUID(created["benchmark_id"]),
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=index != 0,
            )
        )
    await session.flush()
    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        """Record list statements without changing database execution."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        rows, total = await list_owned(
            session,
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            limit=50,
            offset=0,
            shared=True,
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert total == 3
    assert {row.benchmark.name: row.edit_granted for row in rows} == {
        "Shared 0": False,
        "Shared 1": True,
        "Shared 2": True,
    }
    assert len(statements) == 2


async def test_admin_capabilities_on_foreign_benchmark(client, users):
    """An operator gets collection authority without becoming its owner."""
    created = await _create(client)
    path = f"/custom-benchmarks/{created['benchmark_id']}"
    updated = await client.patch(path, headers=as_user(ADMIN), json=BODY)
    assert updated.status_code == 200, updated.text
    assert updated.json()["owner_id"] == OWNER
    assert updated.json()["can_edit"] is True
    assert updated.json()["can_share"] is True
    archived = await client.post(path + "/archive", headers=as_user(ADMIN))
    assert archived.status_code == 200, archived.text
    assert archived.json()["can_edit"] is False
    assert archived.json()["can_share"] is True
