"""Preparation admission, coalescing, backend lifetime and group-task lifecycle."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import prepare_as_worker
from test_human_reviews import EDITOR, OWNER, _cohort, _open, _prepared

from ge_api.db.tables import RunGroup, Task, Trial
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


async def test_a_cohort_refusal_reaches_the_group_read(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """The worker has no caller to tell, so the panel must carry the reason."""
    from ge_api.services import human_review_preparation as preparation

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    monkeypatch.setattr(
        preparation,
        "_check_cohort_original",
        lambda *_args: (_ for _ in ()).throw(
            preparation._CohortRefused("original_mismatch")
        ),
    )
    await prepare_as_worker(client, group_id, task_id, OWNER)
    read = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(OWNER)
    )
    listed = read.json()["tasks"][0]
    assert listed["state"] == "insufficient_eligible_outputs"
    assert listed["coverage"] == [
        {"state": "unavailable", "reason": "original_mismatch", "count": 2}
    ]
    collection = await session.scalar(sa.select(HumanReviewCollection))
    assert collection.state == "insufficient_eligible_outputs"


async def test_a_trial_ingestion_skipped_is_final_for_its_slot(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Ingestion commits with the terminal status, so a skipped trial never arrives."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    await session.execute(sa.delete(Trial).where(Trial.trial_name == "synthetic-0"))
    await session.commit()
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert prepared["state"] == "insufficient_eligible_outputs"
    assert prepared["eligible_count"] == 1
    assert {"state": "unavailable", "reason": "missing_output", "count": 1} in (
        prepared["coverage"]
    )


@pytest.mark.parametrize(
    "failure,state,reason",
    [
        (None, "waiting_for_artifacts", "waiting_for_artifacts"),
        ("missing_artifacts", "waiting_for_artifacts", "missing_artifacts"),
        ("missing_output", "insufficient_eligible_outputs", "missing_output"),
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
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert prepared["state"] == state
    assert prepared["eligible_count"] == 1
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


async def test_slot_preparation_rejects_incompatible_cohort_without_freezing(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A conflicting Original cannot freeze partial membership."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    calls = 0

    async def prepare(*_args, **_kwargs):
        """Expose one incompatible result at the earliest relevant slot."""
        nonlocal calls
        calls += 1
        return _prepared().model_copy(update={"baseline_sha256": str(calls) * 64})

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert prepared["state"] == "insufficient_eligible_outputs"
    assert prepared["coverage"] == [
        {"state": "unavailable", "reason": "original_mismatch", "count": 2}
    ]
    assert calls == 2
    collection = await session.scalar(sa.select(HumanReviewCollection))
    assert collection.state == "insufficient_eligible_outputs"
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
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert prepared["state"] == "insufficient_eligible_outputs"
    assert prepared["coverage"] == [
        {"state": "unavailable", "reason": "duplicate_configuration", "count": 2}
    ]
    assert calls == 1
    assert not list(await session.scalars(sa.select(HumanReviewSample)))


async def test_concurrent_preparation_settles_on_one_collection(
    client, isolated_engine, monkeypatch, bundle_storage, api_app
):
    """Duplicate commands both finish and read the first committed collection."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.deps import get_session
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
    both_started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def blocked(*_args, **_kwargs):
        """Hold each request at its first slot until both are inside preparation."""
        nonlocal calls
        calls += 1
        if calls == 2:
            both_started.set()
        await release.wait()
        return _prepared()

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", blocked
    )
    requests = [
        asyncio.create_task(prepare_as_worker(client, group_id, task_id, OWNER))
        for _ in range(2)
    ]
    await asyncio.wait_for(both_started.wait(), timeout=5)
    release.set()
    responses = await asyncio.gather(*requests)
    assert all(response["state"] == "ready" for response in responses)
    assert len({response["collection_id"] for response in responses}) == 1
    async with factory() as observer:
        collections = sa.select(sa.func.count()).select_from(HumanReviewCollection)
        assert await observer.scalar(collections) == 1
