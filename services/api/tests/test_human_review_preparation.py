"""Preparation admission, coalescing, backend lifetime and group-task lifecycle."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_human_reviews import EDITOR, OWNER, _cohort, _open, _prepared

from ge_api.db.tables import RunGroup, Task
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.testing import as_user


async def test_review_membership_cascades_when_removing_one_task_version(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Deletion keeps the other group member and cascades frozen review children."""
    from test_custom_benchmark_rounds_api import _benchmark

    from ge_api.db.tables import (
        CanonicalDatasetTask,
        RunGroupTask,
    )
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskProvenance, TaskVisibility

    async def authored_custom(db, actor, count=1):
        """Use disposable authored tasks without canonical publication pins."""
        benchmark, tasks = await _benchmark(db, count=count)
        for task in tasks:
            task.state = ReviewState.ACCEPTED
            task.visibility = TaskVisibility.PRIVATE
            assert task.provenance == TaskProvenance.CONTRIBUTED
        db.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=actor,
                granted_by=OWNER,
                can_edit=True,
            )
        )
        return (
            benchmark,
            tasks,
            {
                "custom_benchmark_id": str(benchmark.benchmark_id),
                "selection": {
                    "mode": "subset",
                    "task_ids": [str(task.task_id) for task in tasks],
                },
                "idempotency_key": uuid4().hex,
            },
        )

    monkeypatch.setattr("test_human_reviews._custom", authored_custom)
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, task_count=2
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.task_id == task_id)
        )
        == 0
    )
    path, opened = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="before-task-deletion",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    preview = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    group = await session.get(RunGroup, group_id)
    assert group is not None and group.selected_task_count == 1
    assert await session.get(Task, task_id) is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupTask)
            .where(RunGroupTask.group_id == group_id)
        )
        == 1
    )
    for model in (
        HumanReviewCollection,
        HumanReviewSample,
        HumanReviewPresentation,
        HumanReviewCandidate,
        HumanReviewDecision,
    ):
        assert await session.scalar(sa.select(sa.func.count()).select_from(model)) == 0


@pytest.mark.parametrize("cancel_follower", [False, True])
async def test_concurrent_preparation_joins_one_cohort(
    client, isolated_engine, monkeypatch, bundle_storage, api_app, cancel_follower
):
    """Duplicate commands share artifact work and read their own durable state."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.deps import get_session
    from ge_api.services import human_review_preparation as preparation
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )

    async def session_override():
        """Use independent production-shaped transactions for the concurrency proof."""
        async with factory() as request_session:
            yield request_session
            await request_session.commit()

    api_app.dependency_overrides[get_session] = session_override
    async with factory() as seed:
        seed.add_all(
            User(user_id=name, role=role)
            for name, role in (
                (OWNER, Role.CONTRIBUTOR),
                (EDITOR, Role.CONTRIBUTOR),
                ("dev-lab", Role.LAB),
                ("dev-admin", Role.ADMIN),
            )
        )
        await seed.commit()
        _, group_id, task_id, _ = await _cohort(
            client, seed, None, monkeypatch, bundle_storage, api_app
        )
        await seed.commit()
    started, release, joined, duplicated = (asyncio.Event() for _ in range(4))
    calls = 0

    class TrackedFlights(dict):
        """Expose the follower's join point without sleeps or per-item polling."""

        def get(self, key, default=None):
            """Signal only after the second request found an existing preparation."""
            value = super().get(key, default)
            if value is not None:
                joined.set()
            return value

    async def blocked(*_args, **_kwargs):
        """Count heavy preparation invocations and hold the leader at its first read."""
        nonlocal calls
        calls += 1
        if calls > 1 and not release.is_set():
            duplicated.set()
        started.set()
        await release.wait()
        return _prepared()

    monkeypatch.setattr(preparation, "_IN_FLIGHT", TrackedFlights())
    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", blocked
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}/prepare"
    leader = asyncio.create_task(client.post(path, headers=as_user(OWNER)))
    await asyncio.wait_for(started.wait(), timeout=5)
    follower = asyncio.create_task(client.post(path, headers=as_user(OWNER)))
    try:
        observed = [asyncio.create_task(event.wait()) for event in (joined, duplicated)]
        try:
            await asyncio.wait_for(
                asyncio.wait(observed, return_when=asyncio.FIRST_COMPLETED), timeout=5
            )
            assert not duplicated.is_set(), (
                "duplicate request repeated heavy artifact work"
            )
        finally:
            for task in observed:
                task.cancel()
            await asyncio.gather(*observed, return_exceptions=True)
        assert calls == 1
        assert not follower.done()
        if cancel_follower:
            follower.cancel()
            with pytest.raises(asyncio.CancelledError):
                await follower
            assert not leader.done()
    finally:
        release.set()
        completed = await asyncio.gather(leader, follower, return_exceptions=True)
    responses = completed[:1] if cancel_follower else completed
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["state"] == "ready" for response in responses)
    assert len({response.json()["collection_id"] for response in responses}) == 1
    assert calls == 2


@pytest.mark.parametrize("bound", ["principal", "cohort", "global"])
async def test_preparation_admission_refuses_io_when_a_bound_is_held(
    client, session, users, monkeypatch, bundle_storage, api_app, bound
):
    """The command checks durable admission before any candidate artifact read."""
    from ge_api.services import human_review_admission as admission
    from ge_api.services.human_review_access import renderer_policy_version

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    calls = 0

    async def unexpected_io(*_args, **_kwargs):
        """Record provider I/O when an implementation ignores admission."""
        nonlocal calls
        calls += 1
        return _prepared()

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts",
        unexpected_io,
    )
    if bound == "global":
        monkeypatch.setattr(admission, "MAX_ACTIVE_PREPARATIONS", 1)
    holder = OWNER if bound == "principal" else EDITOR
    policy = renderer_policy_version() if bound == "cohort" else "held-other-policy"
    await session.close()
    async with admission.preparation_reservation(
        session, holder, group_id, task_id, policy
    ) as held:
        assert held
        response = await client.post(
            f"/run-groups/{group_id}/human-review/{task_id}/prepare",
            headers=as_user(OWNER),
        )
        assert response.status_code == 200, response.text
        assert calls == 0
        assert response.json()["state"] == "awaiting_preparation"


async def test_preparation_reclaims_only_dead_backend_reservations(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A crashed owner is reclaimed while the active owner stays idle without locks."""
    from ge_api.db.tables.human_reviews import HumanReviewPreparation
    from ge_api.services.human_review_admission import preparation_reservation

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    bind = session.bind
    engine = bind.engine
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(HumanReviewPreparation).values(
                group_id=group_id,
                task_id=task_id,
                policy_version="orphan",
                principal_id=OWNER,
                token=uuid4(),
                backend_pid=2147483647,
                backend_started_at=datetime.now(UTC),
            )
        )
    async with preparation_reservation(
        session, OWNER, group_id, task_id, "active"
    ) as held:
        assert held
        backend = (
            await session.execute(
                sa.text(
                    "SELECT a.state, a.xact_start FROM pg_stat_activity a "
                    "JOIN human_review_preparations p ON p.backend_pid = a.pid "
                    "AND p.backend_started_at = a.backend_start"
                )
            )
        ).one()
        assert backend.state == "idle"
        assert backend.xact_start is None
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(HumanReviewPreparation)
            )
            == 1
        )
        await session.close()
        async with preparation_reservation(
            session, OWNER, group_id, task_id, "second"
        ) as next_held:
            assert not next_held
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewPreparation)
        )
        == 0
    )


async def test_preparation_backend_redaction_retains_live_reservation(session):
    """Unavailable backend start times fail closed rather than stealing a live lease."""
    from ge_api.services.human_review_admission import orphaned_preparations

    statement = sa.text(
        "SELECT "
        + str(orphaned_preparations()).replace(
            "pg_stat_activity AS a",
            "(SELECT 101 AS pid, NULL::timestamptz AS backend_start) AS a",
        )
        + " AS orphaned FROM "
        "(SELECT 101 AS backend_pid, now() AS backend_started_at) "
        "AS human_review_preparations"
    )
    assert await session.scalar(statement) is False


async def test_preparation_reservation_survives_its_group_deletion(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Deleting a group keeps the resource budget held by its active executor."""
    from ge_api.db.tables.human_reviews import HumanReviewPreparation
    from ge_api.services.human_review_admission import preparation_reservation

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    await session.close()
    async with preparation_reservation(
        session, OWNER, group_id, task_id, "active"
    ) as held:
        assert held
        await session.execute(sa.delete(RunGroup).where(RunGroup.group_id == group_id))
        await session.commit()
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(HumanReviewPreparation)
            )
            == 1
        )
        await session.close()
        async with preparation_reservation(
            session, OWNER, uuid4(), uuid4(), "next"
        ) as second:
            assert not second


@pytest.mark.parametrize(
    "failure,state,reason",
    [
        (None, "waiting_for_artifacts", "waiting_for_artifacts"),
        ("missing_artifacts", "waiting_for_artifacts", "missing_artifacts"),
        ("invalid_provenance", "insufficient_eligible_outputs", "invalid_provenance"),
    ],
)
async def test_slot_preparation_aggregates_mixed_coverage_before_freezing(
    client, session, users, monkeypatch, bundle_storage, api_app, failure, state, reason
):
    """A rejected first slot preserves ordered coverage and the later eligible slot."""
    from ge_api.services.human_review_artifacts import ReviewArtifactError

    _, group_id, task_id, rows = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    calls = []

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Keep one unavailable result beside a complete retained candidate."""
        calls.append(trial_id)
        if len(calls) == 1:
            if failure is not None:
                raise ReviewArtifactError(failure, "synthetic retained evidence")
            return None
        return _prepared(str(trial_id))

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}/prepare"
    response = await client.post(path, headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    assert response.json()["state"] == state
    assert response.json()["eligible_count"] == 1
    collection = await session.scalar(sa.select(HumanReviewCollection))
    ordered_rows = sorted(rows, key=lambda row: row[0].target_ordinal)
    assert collection.coverage == [
        {
            "slot_id": str(ordered_rows[0][0].slot_id),
            "state": "unavailable",
            "reason": reason,
        },
        {"slot_id": str(ordered_rows[1][0].slot_id), "state": "eligible"},
    ]
    assert len(calls) == 2 and calls[0] != calls[1]
    assert not list(await session.scalars(sa.select(HumanReviewSample)))


@pytest.mark.parametrize("failure", ["baseline", "cohort_resource_limit", "policy"])
async def test_slot_preparation_rejects_incompatible_cohort_without_freezing(
    client, session, users, monkeypatch, bundle_storage, api_app, failure
):
    """Baseline, policy and resource conflicts cannot freeze partial membership."""
    from ge_api.services.human_review_artifacts import ReviewArtifactError

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    calls = 0

    async def prepare(*_args, **_kwargs):
        """Expose one incompatible result at the earliest relevant slot."""
        nonlocal calls
        calls += 1
        if failure == "cohort_resource_limit":
            raise ReviewArtifactError(failure, "synthetic cohort budget exhausted")
        if failure == "policy":
            return _prepared().model_copy(update={"policy_version": "obsolete"})
        return _prepared().model_copy(update={"baseline_sha256": str(calls) * 64})

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(OWNER),
    )
    assert response.status_code == 409, response.text
    assert calls == (2 if failure == "baseline" else 1)
    assert not list(await session.scalars(sa.select(HumanReviewCollection)))
    assert not list(await session.scalars(sa.select(HumanReviewSample)))


@pytest.mark.parametrize("first_unavailable", [False, True])
async def test_slot_configuration_deduplication_precedes_later_artifact_work(
    client, session, users, monkeypatch, bundle_storage, api_app, first_unavailable
):
    """Secret-bearing launch entries cannot form duplicate review candidates."""
    from copy import deepcopy

    from ge_api.db.tables import JobSubmission, Trial
    from ge_api.services.human_review_artifacts import ReviewArtifactError

    _, group_id, task_id, rows = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    trials = list(await session.scalars(sa.select(Trial)))
    job = await session.get(JobSubmission, rows[0][1].job_id)
    config = deepcopy(job.harbor_job_config)
    for slot, _current, target in rows:
        trial = next(trial for trial in trials if trial.agent_name == target.harness)
        target.harness, target.model_name, target.harness_version = "codex", None, None
        native = {
            "name": "codex",
            "kwargs": {"api_key": f"synthetic-{slot.target_ordinal}"},
        }
        config["agents"][slot.target_ordinal] = native
        trial.agent_name = "codex"
        trial.harbor_payload = {**trial.harbor_payload, "config": {"agent": native}}
    job.harbor_job_config = config
    await session.commit()
    calls = 0

    async def prepare(*_args, **_kwargs):
        """Keep failed candidate configurations in the cohort deduplication set."""
        nonlocal calls
        calls += 1
        if first_unavailable:
            raise ReviewArtifactError("missing_artifacts", "synthetic publication wait")
        return _prepared()

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(OWNER),
    )
    assert response.status_code == 409, response.text
    assert "duplicate target configurations" in response.text
    assert calls == 1
    assert not list(await session.scalars(sa.select(HumanReviewSample)))
