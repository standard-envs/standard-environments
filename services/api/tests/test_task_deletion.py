"""`POST /tasks/{id}/delete`: an owner deletes a task version and its runs.

Rows follow what a repository import and a benchmark launch write: a private task
version, its custom benchmark membership and import row (repo_imports.py), a run
group pinning it (`run_group_tasks`), and a harbor job with a scored trial.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.base import Base
from ge_api.db.tables import (
    AccessGrant,
    Analysis,
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    Listing,
    ListingSampleTask,
    McpIntake,
    RunGroup,
    RunGroupTask,
    Submission,
    Task,
    Trial,
    TrialReward,
    User,
    ValidityGateRun,
)
from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.db.tables.run_groups import (
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupOperatorRetryRequest,
    RunGroupSampleOrdinal,
    RunGroupTarget,
)
from ge_api.services import owned_run_deletion, task_deletion
from ge_api.services.gate import GATE_KIND
from ge_api.services.task_deletion import (
    CASCADE_OWNERS,
    CHILDREN_OF_OWNERS,
    CLEARED,
    HELD_BY_OTHERS,
    OWNERS_OWN,
    _blocking_columns,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run deletion's bucket and local steps succeed without real storage."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)


async def _imported_task(session, *, visibility=TaskVisibility.PRIVATE) -> Task:
    """A private version a repository import wrote, in a benchmark and a run group."""
    task = Task(
        org="code-review-team",
        name=f"ge-d{uuid4().hex[:4]}",
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Team review",
    )
    task.visibility = visibility
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"repo-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    source = RepoSource(
        owner_id=OWNER,
        installation_id=1,
        github_repo_id=uuid4().int % 2**62,
        github_user_id=3,
        full_name="davidbzyk/general-environments",
        default_branch="main",
        manifest_path="packages/plugins/code-review/se.toml",
    )
    session.add_all([task, benchmark, source])
    await session.flush()
    imported = RepoImport(source_id=source.source_id, commit_sha="a" * 40)
    session.add(imported)
    await session.flush()
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=_digest("manifest"),
        submitted_by=OWNER,
        idempotency_key=uuid4().hex,
        request_digest=_digest(f"request-{uuid4()}"),
        task_set_digest=_digest("set"),
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="gcpbatch",
    )
    session.add(group)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            ),
            RepoImportTask(
                import_id=imported.import_id,
                path="packages/plugins/code-review/evals/team-tasks/ge-d02",
                tree_sha="b" * 40,
                state="done",
                task_id=task.task_id,
            ),
            RunGroupTask(
                group_id=group.group_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            ),
        ]
    )
    await session.flush()
    return task


async def _run(
    session, task: Task, *, status=RunStatus.SUCCEEDED, job_id: UUID | None = None
) -> JobSubmission:
    """A harbor job on `task` with one scored trial, as a finished run leaves it;
    `job_id` pins the id where a test depends on the order ids sort in."""
    job = JobSubmission(
        job_id=job_id or uuid4(),
        submitted_by=OWNER,
        kind="harbor_run",
        status=status,
        environment="gcpbatch",
        task_id=task.task_id,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="ge-d02__1",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="claude-code",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.5, status="scored"
        )
    )
    await session.commit()
    return job


async def _references(session, row: dict) -> dict[str, int]:
    """Every row any foreign key still points at the task `row` with, by column."""
    tasks = Base.metadata.tables["tasks"]
    found = {}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table is not tasks or row[fk.column.name] is None:
                continue
            value = row[fk.column.name]
            count = await session.scalar(
                sa.select(sa.func.count()).select_from(table).where(fk.parent == value)
            )
            if count:
                found[f"{table.name}.{fk.parent.name}"] = count
    return found


async def test_an_owner_deletes_a_task_version_and_its_runs(
    client, session, users
) -> None:
    """The preview counts what goes; the delete purges the run and leaves no row
    pointing at the version, benchmark, run group and import included."""
    task = await _imported_task(session)
    job = await _run(session, task)
    tasks = Base.metadata.tables["tasks"]
    row = dict(
        (await session.execute(sa.select(tasks).where(tasks.c.task_id == task.task_id)))
        .mappings()
        .one()
    )
    task_id, job_id = task.task_id, job.job_id

    preview = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert (
        body["run_count"],
        body["trial_count"],
        body["benchmark_count"],
        body["run_group_count"],
        body["version"],
    ) == (1, 1, 1, 1, 2)
    deleted = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": body["preview_token"]},
        headers=as_user(OWNER),
    )

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted_job_ids"] == [str(job_id)]
    session.expire_all()
    assert await session.get(Task, task_id) is None
    assert await _references(session, row) == {}
    purged = await session.get(JobSubmission, job_id)
    assert purged is not None and purged.purged_at is not None
    rewards = await session.scalar(sa.select(sa.func.count()).select_from(TrialReward))
    assert rewards == 0


async def test_a_task_with_no_runs_deletes_without_a_token(
    client, session, users
) -> None:
    """Nothing to purge, so the preview mints no token and the delete needs none."""
    task = await _imported_task(session)
    await session.commit()

    preview = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.json()["preview_token"] is None
    deleted = await client.post(
        f"/tasks/{task.task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    assert await session.get(Task, task.task_id) is None


async def test_a_running_run_blocks_the_delete(client, session, users) -> None:
    """A queued or running job keeps its task until it ends or is cancelled."""
    task = await _imported_task(session)
    await _run(session, task, status=RunStatus.RUNNING)

    preview = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert preview.status_code == 409
    assert "still queued or running" in preview.json()["detail"]


async def test_runs_must_be_previewed_and_the_token_must_be_this_tasks(
    client, session, users
) -> None:
    """No token, or another task's token, deletes nothing."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    task_id, other_id = task.task_id, other.task_id
    await _run(session, task)
    other_job = (await _run(session, other)).job_id
    elsewhere = await client.post(
        f"/tasks/{other_id}/delete/preview", headers=as_user(OWNER)
    )

    missing = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )
    borrowed = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": elsewhere.json()["preview_token"]},
        headers=as_user(OWNER),
    )

    assert missing.status_code == 409
    assert "preview the deletion first" in missing.json()["detail"]
    assert borrowed.status_code == 409
    assert "preview again" in borrowed.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None
    # Review (PR 844): the borrowed token must not purge the other task's run either.
    assert (await session.get(JobSubmission, other_job)).purged_at is None
    kept = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialReward)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(Trial.job_id == other_job)
    )
    assert kept == 1


async def test_only_the_owner_deletes_and_only_a_private_version(
    client, session, users
) -> None:
    """Another user, or a version others can see, refuses before anything goes."""
    task = await _imported_task(session)
    public = await _imported_task(session, visibility=TaskVisibility.BENCHMARK)
    await session.commit()

    stranger = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(STRANGER)
    )
    benchmark = await client.post(
        f"/tasks/{public.task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert stranger.status_code == 404
    assert "of yours" in stranger.json()["detail"]
    assert benchmark.status_code == 409
    assert "only a private version" in benchmark.json()["detail"]


async def test_a_shared_version_or_another_persons_run_group_refuses(
    client, session, users
) -> None:
    """Review (security, PR task-delete): a shared version may hold other people's
    runs, and another person's run group pinning a private one is theirs to keep."""
    shared = await _imported_task(session, visibility=TaskVisibility.SHARED)
    pinned = await _imported_task(session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(RunGroupTask.task_id == pinned.task_id)
    )
    group.submitted_by = STRANGER
    shared_id, pinned_id = shared.task_id, pinned.task_id
    await session.commit()

    refused_shared = await client.post(
        f"/tasks/{shared_id}/delete/preview", headers=as_user(OWNER)
    )
    refused_pinned = await client.post(
        f"/tasks/{pinned_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert refused_shared.status_code == 409
    assert "only a private version" in refused_shared.json()["detail"]
    assert refused_pinned.status_code == 409
    assert "1 of other people's run groups" in refused_pinned.json()["detail"]
    session.expire_all()
    assert await session.get(Task, pinned_id) is not None


def test_what_refuses_a_delete_is_read_from_the_schema() -> None:
    """A reference that would block the delete or take someone else's rows refuses;
    what the delete clears itself, and what the database nulls, does not."""
    blocking = {table.name for table, _column, _target in _blocking_columns()}

    assert {"listings", "access_grants", "submissions", "prompt_workspace_drafts"} <= (
        blocking
    )
    assert not blocking & {
        "custom_benchmark_tasks",
        "run_group_tasks",
        "repo_import_tasks",
        "job_submissions",
        "trials",
        "tasks",
    }


async def test_an_unknown_task_is_not_found_like_the_other_task_routes(
    client, session, users
) -> None:
    """Review (PR task-delete): gone or not yours is 404, as tasks.py answers; 409
    stays for a version that is held, running or has runs."""
    response = await client.post(
        f"/tasks/{uuid4()}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 404


async def test_a_job_that_also_ran_another_task_refuses(client, session, users) -> None:
    """Review (PR task-delete): run deletion purges a whole job, so a job holding
    another task's trial (corpus ingest writes such jobs) keeps this version."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    task_id = task.task_id
    job = await _run(session, task)
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="ge-d03__1",
            task_id=other.task_id,
            task_name=f"{other.org}/{other.name}",
            task_digest=other.digest,
            agent_name="claude-code",
            submitted_by=OWNER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert "also ran other tasks" in response.json()["detail"]


async def test_a_job_that_also_ran_an_unindexed_task_refuses(
    client, session, users
) -> None:
    """Review (PR 892): a trial of a bundle never indexed has no task_id, and the job
    holding it must refuse too, as `IS DISTINCT FROM` did before."""
    task = await _imported_task(session)
    task_id = task.task_id
    job = await _run(session, task)
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="local__1",
            task_id=None,
            task_name="local/unindexed",
            agent_name="claude-code",
            submitted_by=OWNER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert "also ran other tasks" in response.json()["detail"]


async def test_deleting_a_member_shrinks_its_run_groups(client, session, users) -> None:
    """Review (PR task-delete): a group pinning other tasks keeps a consistent count,
    and a group whose only member was this version goes with it."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    alone = await session.scalar(
        sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task.task_id)
    )
    shared = RunGroup(
        custom_benchmark_id=await session.scalar(
            sa.select(CustomBenchmarkTask.benchmark_id).where(
                CustomBenchmarkTask.task_id == task.task_id
            )
        ),
        dataset_manifest_digest=_digest("manifest"),
        submitted_by=OWNER,
        idempotency_key=uuid4().hex,
        request_digest=_digest(f"request-{uuid4()}"),
        task_set_digest=_digest("set-2"),
        n_attempts=2,
        selected_task_count=2,
        target_count=3,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=12,
        environment="gcpbatch",
    )
    session.add(shared)
    await session.flush()
    session.add_all(
        RunGroupTask(
            group_id=shared.group_id,
            ordinal=ordinal,
            task_id=member.task_id,
            task_digest=member.digest,
            archive_digest=member.archive_digest,
        )
        for ordinal, member in enumerate((task, other))
    )
    task_id, shared_id, other_id = task.task_id, shared.group_id, other.task_id
    await session.commit()

    deleted = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    assert await session.get(RunGroup, alone) is None
    kept = await session.get(RunGroup, shared_id)
    assert kept is not None
    assert (kept.selected_task_count, kept.planned_trial_count) == (1, 6)
    members = await session.scalars(
        sa.select(RunGroupTask.task_id).where(RunGroupTask.group_id == shared_id)
    )
    assert list(members) == [other_id]


async def _held(session, task: Task, table: str) -> None:
    """One row of `table` referencing `task`, as the marketplace writes it."""
    if table == "submissions":
        session.add(Submission(contributor_id=STRANGER, task_id=task.task_id))
    else:
        listing = Listing(
            task_id=task.task_id,
            contributor_id=OWNER,
            title="Team review",
            price_usd_cents=100,
            license="non_exclusive",
        )
        session.add(listing)
        await session.flush()
        if table == "listing_sample_tasks":
            session.add(
                ListingSampleTask(listing_id=listing.listing_id, task_id=task.task_id)
            )
        elif table == "access_grants":
            # A sample grant names the listing it came from (its check constraint).
            session.add(
                AccessGrant(
                    task_id=task.task_id,
                    lab_id=STRANGER,
                    source="sample",
                    listing_id=listing.listing_id,
                )
            )
    await session.flush()


@pytest.mark.parametrize(
    "table", ["submissions", "access_grants", "listing_sample_tasks", "listings"]
)
async def test_a_row_someone_else_holds_refuses_and_keeps_the_version(
    client, session, users, table
) -> None:
    """Review (PR task-delete): held-by-others rows and RESTRICT references refuse by
    table name, before anything is deleted."""
    task = await _imported_task(session)
    await _held(session, task, table)
    task_id = task.task_id
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert f"{table} (1)" in response.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None


@pytest.mark.parametrize("held", ["runs", "trials", "benchmarks", "imports"])
async def test_another_persons_rows_refuse_the_delete(
    client, session, users, held
) -> None:
    """Review (PR task-delete): each kind of row another person holds of the version
    refuses it; the run group kind is covered above."""
    task = await _imported_task(session)
    task_id = task.task_id
    if held == "runs":
        session.add(
            JobSubmission(
                submitted_by=STRANGER,
                kind="harbor_run",
                status=RunStatus.SUCCEEDED,
                environment="gcpbatch",
                task_id=task_id,
                harbor_job_config={},
            )
        )
    elif held == "trials":
        job = await _run(session, task)
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
        trial.submitted_by = STRANGER
    elif held == "benchmarks":
        await session.execute(
            sa.update(CustomBenchmark)
            .where(
                CustomBenchmark.benchmark_id.in_(
                    sa.select(CustomBenchmarkTask.benchmark_id).where(
                        CustomBenchmarkTask.task_id == task_id
                    )
                )
            )
            .values(owner_id=STRANGER)
        )
    else:
        await session.execute(
            sa.update(RepoSource)
            .where(
                RepoSource.source_id.in_(
                    sa.select(RepoImport.source_id)
                    .join(RepoImportTask)
                    .where(RepoImportTask.task_id == task_id)
                )
            )
            .values(owner_id=STRANGER)
        )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert f"1 of other people's {held}" in response.json()["detail"]


async def test_a_run_that_fails_to_purge_keeps_the_version_until_a_fresh_preview(
    client, session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR task-delete): a failed purge keeps the task and says to preview
    again; the fresh preview then finishes the delete."""
    task = await _imported_task(session)
    task_id = task.task_id
    await _run(session, task)
    failing = True

    async def flaky(*_args) -> int:
        """The bucket purge fails once, as an outage would."""
        if failing:
            raise OSError("bucket unreachable")
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", flaky)
    first = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    failed = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": first.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert failed.status_code == 409, failed.text
    assert "preview again to retry" in failed.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None

    failing = False
    again = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    done = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": again.json()["preview_token"]},
        headers=as_user(OWNER),
    )

    assert done.status_code == 200, done.text
    session.expire_all()
    assert await session.get(Task, task_id) is None


async def test_a_reference_that_lands_before_the_commit_refuses_cleanly(
    client, session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR task-delete): a row referencing the version after the last check
    answers 409 "preview again", never a 500."""
    task = await _imported_task(session)
    task_id = task.task_id
    await session.commit()
    shrink = task_deletion._shrink_run_groups

    async def racing(db, version_id) -> None:
        """A listing lands between the final check and the commit."""
        await shrink(db, version_id)
        db.add(
            Listing(
                task_id=version_id,
                contributor_id=OWNER,
                title="Team review",
                price_usd_cents=100,
                license="non_exclusive",
            )
        )

    monkeypatch.setattr(task_deletion, "_shrink_run_groups", racing)

    response = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert "preview again" in response.json()["detail"]


@pytest.mark.parametrize("held", ["analyses", "mcp_intake"])
async def test_a_cascade_never_takes_another_persons_rows(
    client, session, users, held
) -> None:
    """Security review (PR task-delete): an analysis another person filed on the group
    the delete would remove, or their intake on the version, refuses the delete."""
    task = await _imported_task(session)
    task_id = task.task_id
    if held == "analyses":
        group_id = await session.scalar(
            sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task_id)
        )
        session.add(
            Analysis(
                target_kind="run_group",
                group_id=group_id,
                manifest_digest=_digest("analysis"),
                file_count=1,
                unpacked_bytes=1,
                producer="run-analysis",
                submitted_by=STRANGER,
            )
        )
    else:
        session.add(
            McpIntake(
                submitted_by=STRANGER,
                repo_url="https://github.com/acme/mcp-server",
                source_commit="c" * 40,
                scope="task_scoped",
                task_id=task_id,
            )
        )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert f"1 of other people's {held}" in response.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None


#: Column names that say whose row it is; a cascading table carrying one is classified.
_PERSON_COLUMNS = {
    "submitted_by",
    "owner_id",
    "user_id",
    "contributor_id",
    "lab_id",
    "reviewer_id",
    "trusted_by",
    "granted_by",
    "created_by",
}


def test_every_cascading_table_naming_a_person_is_classified() -> None:
    """Security review (PR task-delete): any table a delete reaches by cascade, at any
    depth, that names a person fails here until one of the classified sets has it."""
    tables = Base.metadata.tables
    reached: set[str] = set()
    frontier = ["tasks", "run_groups", *(model.__tablename__ for model in CLEARED)]
    while frontier:
        parent = frontier.pop()
        for table in tables.values():
            cascades = any(
                fk.column.table.name == parent
                and (fk.ondelete or "").upper() == "CASCADE"
                for fk in table.foreign_keys
            )
            if cascades and table.name not in reached | {parent}:
                reached.add(table.name)
                # A held table refuses the delete, so nothing below it cascades.
                if table.name not in HELD_BY_OTHERS:
                    frontier.append(table.name)
    naming = {name for name in reached if _PERSON_COLUMNS & set(tables[name].c.keys())}

    classified = set(CASCADE_OWNERS) | OWNERS_OWN | HELD_BY_OTHERS | CHILDREN_OF_OWNERS
    assert naming - classified == set()


async def test_the_groups_a_delete_removes_are_locked_before_its_last_check(
    client, session, users
) -> None:
    """Security review (PR task-delete): the run groups are locked before the final
    check reads their analyses, so one filed in between cannot go by cascade."""
    task = await _imported_task(session)
    task_id = task.task_id
    await session.commit()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Every statement the delete sends, in order."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        response = await client.post(
            f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
        )
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    locked = next(
        index
        for index, sql in enumerate(statements)
        if "FROM run_groups" in sql and "FOR UPDATE" in sql
    )
    assert any("FROM analyses" in sql for sql in statements[locked:])


async def test_an_analysis_whose_author_was_deleted_is_not_the_owners(
    client, session, users
) -> None:
    """Review (PR task-delete): a deleted author leaves `submitted_by` NULL, which a
    plain != never matched, so the group's analysis went by cascade."""
    task = await _imported_task(session)
    task_id = task.task_id
    group_id = await session.scalar(
        sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task_id)
    )
    session.add(
        Analysis(
            target_kind="run_group",
            group_id=group_id,
            manifest_digest=_digest("orphaned-analysis"),
            file_count=1,
            unpacked_bytes=1,
            producer="run-analysis",
            submitted_by=None,
        )
    )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert "1 of other people's analyses" in response.json()["detail"]


async def test_a_live_validity_gate_run_blocks_the_delete(
    client, session, users
) -> None:
    """Review (PR task-delete): a gate job records its task only on its gate row, so
    a queued one passed admission and lost its subject by cascade."""
    task = await _imported_task(session)
    task_id = task.task_id
    gate = JobSubmission(
        submitted_by=OWNER,
        kind=GATE_KIND,
        status=RunStatus.RUNNING,
        environment="docker",
        harbor_job_config={},
    )
    session.add(gate)
    await session.flush()
    session.add(
        ValidityGateRun(job_id=gate.job_id, task_id=task_id, digest=task.digest)
    )
    await session.commit()

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert "validity gate run" in response.json()["detail"]


async def test_a_benchmark_that_loses_the_member_records_the_change(
    client, session, users
) -> None:
    """Review (PR task-delete): every membership path touches `updated_at`, which the
    benchmark lists sort by; deleting a member does too."""
    task = await _imported_task(session)
    task_id = task.task_id
    benchmark_id = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == task_id
        )
    )
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark_id)
        .values(updated_at=sa.func.now() - sa.text("interval '1 day'"))
    )
    await session.commit()
    before = await session.scalar(
        sa.select(CustomBenchmark.updated_at).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )

    deleted = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    after = await session.scalar(
        sa.select(CustomBenchmark.updated_at).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    assert after > before


#: Job ids where a regrade's source sorts first, so only child-first ordering frees it.
SOURCE_FIRST = UUID(int=1)
REGRADE_LAST = UUID(int=2**128 - 1)


async def test_a_run_and_its_retained_regrade_delete_together(
    client, session, users
) -> None:
    """Review (PR task-delete): a kept regrade blocked its original even when both were
    in the task's deletion, so a regraded task could never be deleted."""
    task = await _imported_task(session)
    task_id = task.task_id
    original = await _run(session, task, job_id=SOURCE_FIRST)
    regrade = await _run(session, task, job_id=REGRADE_LAST)
    regrade.source_agent_job_id = original.job_id
    original_id, regrade_id = original.job_id, regrade.job_id
    await session.commit()

    preview = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["run_count"] == 2
    deleted = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )

    assert deleted.status_code == 200, deleted.text
    assert set(deleted.json()["deleted_job_ids"]) == {str(original_id), str(regrade_id)}


async def test_a_task_with_more_runs_than_one_confirmation_takes_refuses(
    client, session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (PR task-delete): one confirmation purges at most as many runs
    as `/runs/delete` accepts, so a long history cannot hold the pool."""
    monkeypatch.setattr(task_deletion, "MAX_SELECTED_RUNS", 1)
    task = await _imported_task(session)
    task_id = task.task_id
    await _run(session, task)
    await _run(session, task)

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert "this task has 2 runs" in response.json()["detail"]


async def test_a_finished_gate_run_goes_with_the_version_and_its_job_stays(
    client, session, users
) -> None:
    """Review (PR task-delete): a completed gate's row cascades with the version,
    while its job row, with the submitter and spend, stays for the audit."""
    task = await _imported_task(session)
    task_id = task.task_id
    gate = JobSubmission(
        submitted_by=OWNER,
        kind=GATE_KIND,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={},
        estimated_usd=0.25,
    )
    session.add(gate)
    await session.flush()
    session.add(
        ValidityGateRun(job_id=gate.job_id, task_id=task_id, digest=task.digest)
    )
    gate_id = gate.job_id
    await session.commit()

    deleted = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    assert await session.get(ValidityGateRun, gate_id) is None
    kept = await session.get(JobSubmission, gate_id)
    assert kept is not None and kept.purged_at is None and kept.estimated_usd == 0.25


async def test_a_regrade_linked_by_its_retried_trial_deletes_with_its_source(
    client, session, users
) -> None:
    """Review (PR task-delete): a regrade may name its source only by the trial it
    retried; the purge still orders it first so both go in one confirmation."""
    task = await _imported_task(session)
    task_id = task.task_id
    original = await _run(session, task, job_id=SOURCE_FIRST)
    regrade = await _run(session, task, job_id=REGRADE_LAST)
    source_trial = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == original.job_id)
    )
    regrade.retry_of_trial_id = source_trial
    original_id, regrade_id = original.job_id, regrade.job_id
    await session.commit()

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
    assert set(deleted.json()["deleted_job_ids"]) == {str(original_id), str(regrade_id)}


async def test_deleting_a_middle_version_keeps_one_current_version(
    client, session, users
) -> None:
    """Review (PR 844): deleting v2 of v1 -> v2 -> v3 left v1 and v3 both current,
    since the self key's SET NULL cleared v1's successor."""
    middle = await _imported_task(session)

    def version(number: int) -> Task:
        """Another version of the middle task's identity."""
        other = Task(
            org=middle.org,
            name=middle.name,
            version=number,
            digest=_digest(f"task-{uuid4()}"),
            archive_digest=_digest(f"archive-{uuid4()}"),
            contributor_id=OWNER,
            title="Team review",
        )
        other.visibility = TaskVisibility.PRIVATE
        return other

    first, latest = version(1), version(3)
    session.add_all([first, latest])
    await session.flush()
    first.superseded_by_task_id = middle.task_id
    middle.superseded_by_task_id = latest.task_id
    await session.commit()
    first_id, latest_id = first.task_id, latest.task_id

    response = await client.post(
        f"/tasks/{middle.task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    session.expire_all()
    assert (await session.get(Task, first_id)).superseded_by_task_id == latest_id


async def test_a_version_deleted_during_admission_is_not_found(
    client, session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 844): a version another confirmation deleted between the owner read
    and the reference read raised NoResultFound, a 500."""
    task = Task(
        org="code-review-team",
        name=f"ge-d{uuid4().hex[:4]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Team review",
    )
    task.visibility = TaskVisibility.PRIVATE
    session.add(task)
    await session.commit()
    owned = task_deletion._owned_task

    async def vanishing(db, owner_id, task_id) -> Task:
        """Reads the version, then the other confirmation deletes it."""
        found = await owned(db, owner_id, task_id)
        await db.execute(sa.delete(Task).where(Task.task_id == task_id))
        return found

    monkeypatch.setattr(task_deletion, "_owned_task", vanishing)

    response = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 404, response.text


async def _retry_request(session, task: Task, table: str) -> None:
    """Another person's retry request on the version's sole-member group, as the
    operator retry and the per-slot retry write them."""
    group_id = await session.scalar(
        sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task.task_id)
    )
    if table == "run_group_operator_retry_requests":
        session.add(
            RunGroupOperatorRetryRequest(
                group_id=group_id,
                submitted_by=STRANGER,
                idempotency_key=uuid4().hex,
                request_digest=_digest("operator-retry"),
                max_replacements=1,
                affected_count=0,
                created_count=0,
                skipped_count=0,
            )
        )
        await session.commit()
        return
    source, replacement = await _run(session, task), await _run(session, task)
    session.add_all(
        [
            RunGroupTarget(group_id=group_id, ordinal=0, harness="claude-code"),
            RunGroupSampleOrdinal(group_id=group_id, sample_ordinal=0, n_attempts=1),
        ]
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        group_id=group_id, task_id=task.task_id, target_ordinal=0, sample_ordinal=0
    )
    session.add(slot)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=0,
            group_id=group_id,
            task_id=task.task_id,
            job_id=source.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=1,
            group_id=group_id,
            task_id=task.task_id,
            job_id=replacement.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=source.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptRetryRequest(
            slot_id=slot.slot_id,
            group_id=group_id,
            task_id=task.task_id,
            submitted_by=STRANGER,
            idempotency_key=uuid4().hex,
            request_digest=_digest("attempt-retry"),
            source_attempt_number=0,
            source_job_id=source.job_id,
            reason_code=SystemErrorKind.RATE_LIMIT,
            next_attempt_at=datetime.now(UTC),
            max_retries=1,
            replacement_attempt_number=1,
            replacement_job_id=replacement.job_id,
        )
    )
    await session.commit()


@pytest.mark.parametrize(
    "table",
    ["run_group_attempt_retry_requests", "run_group_operator_retry_requests"],
)
async def test_another_persons_retry_request_refuses_the_delete(
    client, session, users, table
) -> None:
    """Review (PR 844): another person's retry request on the version, or on the
    group the delete removes, refuses it and both rows stay."""
    task = await _imported_task(session)
    task_id = task.task_id
    await _retry_request(session, task, table)

    response = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text
    assert f"1 of other people's {table}" in response.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None
    rows = await session.scalar(
        sa.select(sa.func.count()).select_from(Base.metadata.tables[table])
    )
    assert rows == 1


async def test_a_delete_locks_identity_then_benchmarks_then_the_task(
    client, session, users
) -> None:
    """Review (PR 844): a version save locks the identity before its benchmarks and a
    launch its benchmark before the task, so the delete takes them in that order."""
    task = await _imported_task(session)
    task_id = task.task_id
    await session.commit()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Every statement the delete sends, in order."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        response = await client.post(
            f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
        )
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text

    def first(test) -> int:
        """Where the first statement matching `test` was sent."""
        return next(index for index, sql in enumerate(statements) if test(sql))

    benchmarks = first(
        lambda sql: "FROM custom_benchmarks" in sql and "FOR UPDATE" in sql
    )
    identity = first(lambda sql: "pg_advisory_xact_lock" in sql)
    version = first(lambda sql: "FROM tasks" in sql and "FOR UPDATE" in sql)
    assert identity < benchmarks < version


async def test_a_saved_comparison_is_named_before_deleting_its_source_task(
    client, session, users
) -> None:
    """Pinned source reports are refused in preview, before any runs are removed."""
    from ge_api.db.tables import AnalysisSource

    task = await _imported_task(session)
    group_id = await session.scalar(
        sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task.task_id)
    )
    source = Analysis(
        target_kind="run_group",
        group_id=group_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(source)
    await session.flush()
    comparison = Analysis(
        target_kind="comparison",
        baseline_analysis_id=source.analysis_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(comparison)
    await session.flush()
    session.add(
        AnalysisSource(
            analysis_id=comparison.analysis_id, source_analysis_id=source.analysis_id
        )
    )
    await session.commit()
    response = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert response.status_code == 409, response.text
    assert "saved analysis comparisons" in response.json()["detail"]


@pytest.mark.parametrize("stage", ["preview", "confirm", "final"])
async def test_followup_in_surviving_group_blocks_source_task_deletion(
    client, session, users, monkeypatch, stage
) -> None:
    """Same-benchmark membership does not put surviving groups in the deletion set."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    source_group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupTask)
        .where(RunGroupTask.task_id == task.task_id)
    )
    survivor = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupTask)
        .where(RunGroupTask.task_id == other.task_id)
    )
    survivor.custom_benchmark_id = source_group.custom_benchmark_id
    source = Analysis(
        target_kind="run_group",
        group_id=source_group.group_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    source.analysis_id = uuid4()
    job = await _run(session, task)
    await session.commit()
    token = None
    if stage != "preview":
        preview = await client.post(
            f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
        )
        assert preview.status_code == 200, preview.text
        token = preview.json()["preview_token"]
    followup = Analysis(
        target_kind="run_group",
        group_id=survivor.group_id,
        previous_analysis_id=source.analysis_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    if stage == "final":

        async def add_followup(current, *args, **kwargs):
            """Introduce a committed pin before the final locked admission."""
            current.add(source)
            await current.flush()
            current.add(followup)
            await current.commit()
            return {"deleted_job_ids": [], "failed_job_ids": []}

        monkeypatch.setattr(task_deletion, "delete_owned_runs", add_followup)
    else:
        session.add(source)
        await session.flush()
        session.add(followup)
        await session.commit()
    response = await client.post(
        f"/tasks/{task.task_id}/delete/preview"
        if stage == "preview"
        else f"/tasks/{task.task_id}/delete",
        json={} if stage == "preview" else {"preview_token": token},
        headers=as_user(OWNER),
    )
    assert response.status_code == 409, response.text
    assert "saved analysis follow-ups" in response.json()["detail"]
    assert await session.get(Task, task.task_id) is not None
    assert (
        await session.scalar(
            sa.select(Analysis.previous_analysis_id).where(
                Analysis.analysis_id == followup.analysis_id
            )
        )
        == source.analysis_id
    )
    assert (
        await session.scalar(
            sa.select(JobSubmission.purged_at).where(JobSubmission.job_id == job.job_id)
        )
        is None
    )


async def test_task_deletion_preserves_analyses_between_sole_groups(
    client, session, users
) -> None:
    """Parent deletion preserves analyses until explicit analysis cleanup."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    group_ids = list(
        await session.scalars(
            sa.select(RunGroupTask.group_id).where(
                RunGroupTask.task_id.in_([task.task_id, other.task_id])
            )
        )
    )
    await session.execute(
        sa.update(RunGroupTask)
        .where(RunGroupTask.task_id == other.task_id)
        .values(
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    source = Analysis(
        target_kind="run_group",
        group_id=group_ids[0],
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(source)
    await session.flush()
    followup = Analysis(
        target_kind="run_group",
        group_id=group_ids[1],
        previous_analysis_id=source.analysis_id,
        producer="run-analysis",
        submitted_by=OWNER,
        status="queued",
    )
    session.add(followup)
    await session.commit()
    task_id, source_id, followup_id = (
        task.task_id,
        source.analysis_id,
        followup.analysis_id,
    )
    response = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )
    assert response.status_code == 409, response.text
    session.expire_all()
    assert await session.get(Task, task_id) is not None
    assert await session.get(Analysis, source_id) is not None
    assert await session.get(Analysis, followup_id) is not None


async def _wait_locked(observer, pid: int, pending: asyncio.Task) -> None:
    """Require an actual PostgreSQL lock wait rather than a scheduling delay."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("competing transaction did not wait on a PostgreSQL lock")


async def test_shrink_run_groups_locks_in_group_id_order(isolated_engine) -> None:
    """`_shrink_run_groups` locks run groups in `group_id` order so it cannot 40P01
    deadlock with callers that lock multiple groups in `RunGroup.group_id` order."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    low_id = UUID("00000000-0000-4000-8000-000000000001")
    high_id = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        task = Task(
            org="code-review-team",
            name=f"ge-lock-{uuid4().hex[:4]}",
            version=1,
            digest=_digest("lock-order-task"),
            archive_digest=_digest("lock-order-archive"),
            contributor_id=OWNER,
            title="Lock order task",
        )
        task.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"lock-order-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, benchmark])
        await seed.flush()
        # Insert high_id before low_id so heap order opposes RunGroup.group_id order.
        for group_id in (high_id, low_id):
            seed.add(
                RunGroup(
                    group_id=group_id,
                    custom_benchmark_id=benchmark.benchmark_id,
                    dataset_manifest_digest=_digest(f"manifest-{group_id}"),
                    submitted_by=OWNER,
                    idempotency_key=f"lock-{group_id}",
                    request_digest=_digest(f"request-{group_id}"),
                    task_set_digest=_digest("set"),
                    n_attempts=1,
                    selected_task_count=2,
                    target_count=1,
                    retry_max_retries=0,
                    retry_spend_ceiling_usd=Decimal(0),
                    planned_trial_count=2,
                    environment="gcpbatch",
                )
            )
            await seed.flush()
            seed.add(
                RunGroupTask(
                    group_id=group_id,
                    ordinal=0,
                    task_id=task.task_id,
                    task_digest=task.digest,
                    archive_digest=task.archive_digest,
                )
            )
            await seed.flush()
        await seed.commit()
        task_id = task.task_id

    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        """Capture SQL sent by `_shrink_run_groups`."""
        statements.append(statement)

    pending: asyncio.Task | None = None
    async with (
        factory() as holder,
        factory() as shrinking,
        factory() as checker,
        factory() as observer,
    ):
        try:
            await holder.execute(
                sa.select(RunGroup.group_id)
                .where(RunGroup.group_id == low_id)
                .with_for_update()
            )
            pid = await shrinking.scalar(sa.text("SELECT pg_backend_pid()"))
            sa.event.listen(
                isolated_engine.sync_engine, "before_cursor_execute", record
            )
            pending = asyncio.create_task(
                task_deletion._shrink_run_groups(shrinking, task_id)
            )
            await _wait_locked(observer, pid, pending)
            # While shrinking waits on low_id, high_id must still be unlocked.
            locked_high = await checker.scalar(
                sa.select(RunGroup.group_id)
                .where(RunGroup.group_id == high_id)
                .with_for_update(nowait=True)
            )
            assert locked_high == high_id
            await checker.rollback()
            await holder.rollback()
            await asyncio.wait_for(pending, 5)
            await shrinking.commit()
        finally:
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", record
            )
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await checker.rollback()
            await holder.rollback()
            await shrinking.rollback()

    shrink_sql = next(sql for sql in statements if "FOR UPDATE OF run_groups" in sql)
    assert "ORDER BY run_groups.group_id" in shrink_sql
