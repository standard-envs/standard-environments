"""The dataset leaderboard counts a task's runs across its versions."""

from __future__ import annotations

import itertools
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from dataset_reads_api_support import (
    READER,
    _digest,
    _publication,
    _run,
    _score,
    two_publications,  # noqa: F401  (fixture)
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    CompletedRound,
    Task,
    Trial,
)
from ge_api.services import pass_timing
from ge_api.services.completed_rounds import register_completed_rounds
from ge_api.testing import as_user, drain_score_queue, worker_sessions
from ge_core.config import TemporalSettings
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.service import JobService

FIRST = datetime(2026, 9, 20, tzinfo=UTC)


async def _republish(
    session: AsyncSession, alpha: UUID, *, changed: int, version: int = 2
) -> tuple[UUID, list[Task]]:
    """Alpha 2.0.0 with task `changed` rewritten as `version`: its id, pinned tasks."""
    new = await _publication(
        session,
        name="alpha",
        version="2.0.0",
        seed="a2",
        task_count=3,
    )
    # The catalog lists a name's newest publication; one transaction ties created_at.
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == new)
        .values(created_at=sa.func.now() + timedelta(seconds=1))
    )
    members = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == alpha)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    pinned: list[Task] = []
    for member in members:
        task = await session.get(Task, member.task_id)
        assert task is not None
        if member.ordinal == changed:
            task = await _task_version(session, task, version)
        pinned.append(task)
        session.add(
            CanonicalDatasetTask(
                dataset_id=new,
                ordinal=member.ordinal,
                source_task_id=member.source_task_id,
                harbor_name=member.harbor_name,
                bundle_path=member.bundle_path,
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=member.bundle_manifest_digest,
                step_count=member.step_count,
                verifier_environment_mode=member.verifier_environment_mode,
                environment_type=member.environment_type,
                criterion_count=member.criterion_count,
                dimensions=member.dimensions,
                app_identities=member.app_identities,
            )
        )
    await session.flush()
    return new, pinned


async def _task_version(session: AsyncSession, task: Task, version: int) -> Task:
    """A new version row of *task*'s org/name, with its own bytes."""
    row = Task(
        org=task.org,
        name=task.name,
        version=version,
        digest=_digest(f"{task.digest}-v{version}"),
        archive_digest=_digest(f"{task.digest}-a{version}"),
        contributor_id=task.contributor_id,
        title=task.title,
        domain=task.domain,
        state=task.state,
        provenance=task.provenance,
    )
    row.visibility = TaskVisibility.BENCHMARK
    session.add(row)
    await session.flush()
    return row


async def _complete_round(
    session: AsyncSession, tasks: list[Task], *, at: datetime = FIRST
) -> None:
    """One scored run per task, all in one configuration."""
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"{task.digest}-{index}-{at.isoformat()}",
            value=0.5,
            config_version="1.0.0",
            finished_at=at,
        )


async def _board(client, dataset_id: UUID) -> dict:
    """The dataset's public leaderboard page."""
    response = await client.get(
        f"/datasets/{dataset_id}/leaderboard", headers=as_user(READER)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _first_alpha_tasks(session: AsyncSession, alpha: UUID) -> list[Task]:
    """Alpha 1.0.0's pinned tasks in order."""
    return list(
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == alpha)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )


async def test_runs_of_an_older_task_version_still_complete_the_round(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old)
    new, pinned = await _republish(session, two_publications["alpha"], changed=2)

    board = await _board(client, new)

    [row] = board["items"]
    assert (row["round_number"], row["task_count"]) == (1, 3)
    assert row["older_version_task_count"] == 1
    assert board["nearest_incomplete_round"] is None
    assert pinned[2].task_id != old[2].task_id


async def test_a_rerun_on_the_new_version_replaces_the_older_one(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old)
    new, pinned = await _republish(session, two_publications["alpha"], changed=2)
    await _complete_round(session, [pinned[2]], at=FIRST + timedelta(days=1))

    board = await _board(client, new)

    [row] = board["items"]
    assert (row["round_number"], row["older_version_task_count"]) == (1, 0)
    assert board["nearest_incomplete_round"] is None


async def test_a_version_newer_than_the_pinned_one_does_not_count(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old[:2])
    newer = await _task_version(session, old[2], 3)
    await _complete_round(session, [newer])

    board = await _board(client, two_publications["alpha"])

    assert board["items"] == []
    assert board["nearest_incomplete_round"]["covered_task_count"] == 2


async def test_a_run_of_an_unindexed_revision_stays_off(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old[:2])
    job = await _run(session, old[2], status=RunStatus.SUCCEEDED)
    trial = await _score(
        session, job, old[2], seed="by-name", config_version="1.0.0", finished_at=FIRST
    )
    trial.task_digest = _digest("bytes no task row names")
    await session.flush()

    board = await _board(client, two_publications["alpha"])

    assert board["items"] == []
    assert board["nearest_incomplete_round"]["covered_task_count"] == 2


async def test_a_private_older_version_is_never_counted(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old[:2])
    old[2].visibility = TaskVisibility.PRIVATE
    await session.flush()
    await _complete_round(session, [old[2]])
    new, _ = await _republish(session, two_publications["alpha"], changed=2)

    board = await _board(client, new)

    assert board["items"] == []
    assert board["nearest_incomplete_round"]["covered_task_count"] == 2


async def test_a_replaced_trial_bumps_the_stored_round_and_names_versions(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old)
    new, pinned = await _republish(session, two_publications["alpha"], changed=2)
    assert await _register(session) >= 1
    stored = (
        await session.scalars(
            sa.select(CompletedRound).where(CompletedRound.dataset_id == new)
        )
    ).one()
    before = await client.get(f"/rounds/{stored.round_id}", headers=as_user(READER))
    assert before.status_code == 200, before.text
    versions = {m["task_id"]: m["task_version"] for m in before.json()["members"]}
    assert versions[str(old[2].task_id)] == 1

    await _complete_round(session, [pinned[2]], at=FIRST + timedelta(days=1))
    await _register(session)

    after = await client.get(f"/rounds/{stored.round_id}", headers=as_user(READER))
    assert after.json()["revision"] == 2
    versions = {m["task_id"]: m["task_version"] for m in after.json()["members"]}
    assert versions[str(pinned[2].task_id)] == 2
    assert str(old[2].task_id) not in versions


async def test_catalog_counts_and_labels_runs_of_older_versions(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old)
    new, pinned = await _republish(session, two_publications["alpha"], changed=2)

    page = await client.get("/datasets", headers=as_user(READER))
    [alpha] = [i for i in page.json()["items"] if i["name"] == "alpha"]
    assert (alpha["dataset_id"], alpha["scored_run_count"]) == (str(new), 3)
    runs = await client.get(
        f"/runs?dataset_id={new}&graded_only=true", headers=as_user(READER)
    )
    labelled = {row["task_id"]: row["task_version"] for row in runs.json()["items"]}
    assert labelled == {str(task.task_id): 1 for task in old}
    detail = await client.get(f"/datasets/{new}", headers=as_user(READER))
    assert detail.json()["scored_run_count"] == 3
    assert pinned[2].version == 2


async def test_progress_names_older_coverage_and_the_version_still_needed(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, [old[0], old[2]])
    new, pinned = await _republish(session, two_publications["alpha"], changed=2)

    progress = (await _board(client, new))["nearest_incomplete_round"]

    assert (progress["covered_task_count"], progress["older_version_task_count"]) == (
        2,
        1,
    )
    [missing] = progress["missing_tasks"]
    assert (missing["task_id"], missing["task_version"]) == (
        str(pinned[1].task_id),
        1,
    )
    await _complete_round(session, [old[1]])
    await _complete_round(session, [pinned[2]], at=FIRST + timedelta(days=1))
    after = (await _board(client, new))["items"]
    assert [row["older_version_task_count"] for row in after] == [0]


async def test_an_import_on_an_older_version_still_counts_as_imported(
    client,
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == old[2].task_id)
    )
    assert trial is not None
    session.add(
        CliJobImport(
            job_id=trial.job_id,
            projection_kind=CLI_TASK_RUN,
            source_harbor_job_id=uuid4(),
            source_trial_id=trial.trial_id,
            source_job_digest=_digest("imported-job"),
            source_trial_digest=_digest("imported-trial"),
            source_report_digest=None,
            executed_task_digest=old[2].digest,
            canonical_task_id=old[2].task_id,
            canonical_task_digest=old[2].digest,
            dataset_id=two_publications["alpha"],
            artifact_ref="gs://benchmark/imported-trial",
            importer_version="test",
        )
    )
    new, _ = await _republish(session, two_publications["alpha"], changed=2)

    [row] = (await _board(client, new))["items"]

    assert (row["imported_task_count"], row["older_version_task_count"]) == (1, 1)


async def _register(session):
    """Project queued families, then run the round sweep, as the worker does."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)


async def test_a_round_registry_run_logs_each_step_and_what_it_read(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
    monkeypatch,
    caplog,
) -> None:
    """The round registry's housekeeping line adds the datasets and rounds it checked
    and each step's milliseconds."""
    # The fixture's publishes queue both families; settle them so the sweep reads one.
    await _register(session)
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_round(session, old, at=datetime.now(UTC))
    await drain_score_queue(session)
    await session.flush()
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = worker_sessions(session)
    activities = JobActivities(
        service,
        object(),  # type: ignore[arg-type]
        TemporalSettings(),
        host_queue=None,
    )
    # One millisecond per read of the clock, so a step that ran reads above 0.
    ticks = itertools.count()
    monkeypatch.setattr(
        pass_timing, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 1000)
    )

    with caplog.at_level(logging.INFO, logger="ge_worker.activities"):
        await activities.housekeeping("register_completed_rounds")

    (line,) = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("housekeeping row=")
    ]
    steps = ("datasets", "lock", "rounds", "stored", "apply", "flush")
    ran = "".join(rf" {step}_ms=[1-9]\d*" for step in (*steps, "commit"))
    assert re.fullmatch(
        r"housekeeping row=register_completed_rounds ms=\d+ result=1"
        rf" datasets=1 rounds=1{ran}",
        line,
    ), line
