"""A task's review compares its runs across every run group on the benchmark."""

from datetime import timedelta
from uuid import UUID

import sqlalchemy as sa
from human_review_artifact_fixtures import prepare_as_worker
from test_human_reviews import OWNER, _benchmark, _finish, _launch, _stub_preparation

from ge_api.db.tables import RunGroup, RunGroupTask
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewPresentation,
)
from ge_api.db.tables.run_groups import RunGroupReviewEvent
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import _inventory
from ge_api.testing import as_user


async def _groups(client, session, monkeypatch, bundle_storage, api_app, *agents):
    """Launch one single-model group per agent on one review-declared benchmark."""
    benchmark, task, body = await _benchmark(session)
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    launched = [await _launch(client, session, body, [agent]) for agent in agents]
    return benchmark, task, body, [group_id for group_id, _rows in launched]


async def _revision(session, group_id):
    """Read the group's review event counter."""
    return await session.scalar(
        sa.select(RunGroupReviewEvent.revision).where(
            RunGroupReviewEvent.group_id == group_id
        )
    )


async def test_runs_from_separate_launches_form_one_comparison(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Single-model launches on one task form one review, opened from any group."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )

    prepared = await prepare_as_worker(client, groups[0], task.task_id, OWNER)

    assert prepared["state"] == "ready"
    assert prepared["eligible_count"] == 2
    opened = [
        await client.post(
            f"/run-groups/{group_id}/human-review/{task.task_id}/open",
            headers=as_user(OWNER),
        )
        for group_id in groups
    ]
    assert [reply.status_code for reply in opened] == [200, 200]
    first, second = (reply.json() for reply in opened)
    assert first["collection_id"] == second["collection_id"]
    assert first["presentation_id"] == second["presentation_id"]
    assert len(first["candidates"]) == 2
    panel = await client.get(
        f"/run-groups/{groups[1]}/human-review", headers=as_user(OWNER)
    )
    [row] = [item for item in panel.json()["tasks"] if item["supported"]]
    assert (row["state"], row["eligible_count"], row["round_number"]) == (
        "ready",
        2,
        1,
    )


async def test_an_unchanged_task_is_not_rewritten_or_announced(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A sweep pass over a task whose runs have not moved writes nothing."""
    benchmark, task, body = await _benchmark(session)
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    benchmark_id, task_id = benchmark.benchmark_id, task.task_id
    done, _ = await _launch(client, session, body, ["nop"])
    running, _ = await _launch(client, session, body, ["oracle"], finish=False)
    await prepare_as_worker(client, done, task_id, OWNER)
    session.expire_all()
    before = await _revision(session, running)
    stamp = await session.scalar(
        sa.select(HumanReviewCollection.updated_at).where(
            HumanReviewCollection.custom_benchmark_id == benchmark_id
        )
    )

    again = await prepare_as_worker(client, running, task_id, OWNER)

    session.expire_all()
    assert again["state"] == "collecting_runs"
    assert await _revision(session, running) == before
    assert (
        await session.scalar(
            sa.select(HumanReviewCollection.updated_at).where(
                HumanReviewCollection.custom_benchmark_id == benchmark_id
            )
        )
        == stamp
    )


async def test_a_run_still_going_does_not_hold_the_review(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Two finished runs open a review while a third launch is still running."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    await _launch(client, session, body, ["nop"], finish=False)

    prepared = await prepare_as_worker(client, groups[0], task.task_id, OWNER)

    assert prepared["state"] == "ready"
    assert (prepared["eligible_count"], prepared["intended_count"]) == (2, 3)
    assert {"state": "running", "reason": None, "count": 1} in prepared["coverage"]


async def test_a_later_run_starts_a_new_round_and_keeps_the_old_decision(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Round 1's saved decision stays; the newest round holds every usable output."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="round-one",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text

    await _finish(session, late_rows)
    prepared = await prepare_as_worker(client, late, task_id, OWNER)

    assert (prepared["state"], prepared["round_number"]) == ("ready", 2)
    assert prepared["eligible_count"] == 3
    assert prepared["presentation_id"] is None
    session.expire_all()
    rounds = (
        await session.execute(
            sa.select(
                HumanReviewCollection.round_number,
                sa.func.count(HumanReviewPresentation.presentation_id),
            )
            .outerjoin(
                HumanReviewPresentation,
                HumanReviewPresentation.collection_id
                == HumanReviewCollection.collection_id,
            )
            .where(HumanReviewCollection.task_id == task_id)
            .group_by(HumanReviewCollection.round_number)
            .order_by(HumanReviewCollection.round_number)
        )
    ).all()
    assert [tuple(row) for row in rounds] == [(1, 1), (2, 0)]


async def test_a_private_group_stays_out_of_the_shared_comparison(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A group the benchmark's shares hide is compared only with its owner's own."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle", "nop"
    )
    task_id, hidden = task.task_id, groups[2]
    group = await session.get(RunGroup, hidden)
    group.owner_only = True
    await session.commit()

    shared = await prepare_as_worker(client, groups[0], task_id, OWNER)
    private = await prepare_as_worker(client, hidden, task_id, OWNER)

    assert (shared["state"], shared["eligible_count"], shared["intended_count"]) == (
        "ready",
        2,
        2,
    )
    assert (private["state"], private["intended_count"]) == (
        "insufficient_eligible_outputs",
        1,
    )


async def test_an_export_keeps_the_round_its_reveal_check_read(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A round committed after the reveal check never leaks into the export."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    late, late_rows = await _launch(client, session, body, ["nop"], finish=False)
    await prepare_as_worker(client, groups[0], task_id, OWNER)
    path = f"/run-groups/{groups[0]}/human-review/{task_id}"
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="round-one",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    await _finish(session, late_rows)
    assert (await prepare_as_worker(client, late, task_id, OWNER))["round_number"] == 2
    real = reads.read_human_review

    async def read_before_round_two(*args, **kwargs):
        """What the reveal check saw just before the worker committed round 2."""
        current = await real(*args, **kwargs)
        return current.model_copy(
            update={
                "collection_id": UUID(opened["collection_id"]),
                "presentation_id": UUID(opened["presentation_id"]),
                "revealed": True,
            }
        )

    monkeypatch.setattr(reads, "read_human_review", read_before_round_two)
    exported = await client.get(path + "/export", headers=as_user(OWNER))

    assert exported.status_code == 200, exported.text
    assert exported.json()["collection_id"] == opened["collection_id"]
    assert len(exported.json()["machine_measures"]) == 2


async def test_a_save_takes_the_scope_lock_before_reading_the_round(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Saves serialize with round creation, so a new round cannot slip in mid-save."""
    _, task, _, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    path = f"/run-groups/{groups[0]}/human-review/{task.task_id}"
    await prepare_as_worker(client, groups[0], task.task_id, OWNER)
    opened = (await client.post(path + "/open", headers=as_user(OWNER))).json()
    events: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        """Name the scope lock and every read of a round, in order."""
        if "pg_advisory_xact_lock" in statement:
            events.append("lock")
        elif "FROM human_review_collections" in statement:
            events.append("round")

    connection = (await session.connection()).sync_connection
    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        saved = await client.put(
            path + "/decision",
            json=dict(
                presentation_id=opened["presentation_id"],
                expected_revision=0,
                idempotency_key="locked",
                outcome="favorite",
                selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
            ),
            headers=as_user(OWNER),
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)

    assert saved.status_code == 200, saved.text
    assert events[:2] == ["lock", "round"]


async def test_a_launch_that_changes_the_contract_moves_the_identity(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A running launch under new review settings is seen before candidates rendered
    under the old ones can be recorded with its contract."""
    _, task, body, groups = await _groups(
        client, session, monkeypatch, bundle_storage, api_app, "nop", "oracle"
    )
    task_id = task.task_id
    _, _, _, before = await _inventory(
        session, await session.get(RunGroup, groups[0]), task_id
    )
    late, _ = await _launch(client, session, body, ["nop"], finish=False)
    row = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == late, RunGroupTask.task_id == task_id
        )
    )
    # A re-import with changed review settings captures a new contract digest.
    row.review_snapshot = {**row.review_snapshot, "digest": "sha256:" + "f" * 64}
    # One test transaction stamps every launch at the same now(); production does not.
    first = await session.get(RunGroup, groups[0])
    (await session.get(RunGroup, late)).created_at = first.created_at + timedelta(
        minutes=5
    )
    await session.commit()

    _, contract, _, after = await _inventory(
        session, await session.get(RunGroup, groups[0]), task_id
    )

    assert contract.group_id == late
    assert after != before
