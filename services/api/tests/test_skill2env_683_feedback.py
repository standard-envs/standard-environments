"""Exercise retained history, approved visibility and the conversion downgrade."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from custom_benchmarks_api_support import _forks
from skill2env_support import GENERATION_KIND, OPTIONS, SNAPSHOT, accepted_parent
from skill2env_support import request as generation_request
from sqlalchemy.orm import Session
from test_migrations import _alembic_config
from test_runs_surface import _run, _stats, _trial
from test_skill2env_benchmark_feedback import FIELDS

from ge_api.db.schema_revision import alembic_head
from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    ScoreRefreshQueue,
    Skill2EnvGeneration,
    Skill2EnvShareRequest,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    User,
)
from ge_api.db.tables.run_purges import RunPurgePreviewToken
from ge_api.services import custom_benchmarks
from ge_api.services.run_visibility import job_visible_to, task_graded_counts
from ge_api.services.visibility import public_task_trial_clause
from ge_api.testing import as_user, temporary_migrated_database
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


@pytest.mark.parametrize(
    "visibility",
    [TaskVisibility.PRIVATE, TaskVisibility.LISTED, TaskVisibility.BENCHMARK],
)
async def test_approved_generated_runs_follow_task_visibility(
    session, users, bundle_storage, tmp_path, visibility
):
    """Approval permits ordinary public run rules without exposing private tasks."""
    task = await accepted_parent(
        session, bundle_storage, tmp_path, "approved-run", generated=True
    )
    task.visibility = visibility
    job = await _run(session, task=task, submitted_by=OWNER, status=RunStatus.SUCCEEDED)
    await _stats(session, job, cost_usd=0)
    trial = await _trial(
        session, job=job, task=task, submitted_by=OWNER, rewards={"reward": 1}
    )
    trial.finished_at = datetime.now(UTC)
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    for principal, expected in (
        (stranger, visibility is not TaskVisibility.PRIVATE),
        (None, visibility is TaskVisibility.BENCHMARK),
        (Principal(user_id=OWNER, role=Role.CONTRIBUTOR), True),
    ):
        assert (
            bool(
                await session.scalar(
                    sa.select(JobSubmission.job_id).where(
                        JobSubmission.job_id == job.job_id, job_visible_to(principal)
                    )
                )
            )
            is expected
        )
    assert bool(
        await session.scalar(
            sa.select(Trial.trial_id).where(
                Trial.trial_id == trial.trial_id, public_task_trial_clause()
            )
        )
    ) is (visibility is not TaskVisibility.PRIVATE)


async def test_graded_purged_history_remains_explicitly_readable(
    client, session, users, bundle_storage, tmp_path
):
    """Requested owner history includes graded purged rows, but public counts do not."""
    task = await accepted_parent(
        session, bundle_storage, tmp_path, "purged-history", generated=False
    )
    task.visibility = TaskVisibility.BENCHMARK
    job = await _run(session, task=task, submitted_by=OWNER, status=RunStatus.SUCCEEDED)
    await _stats(session, job, cost_usd=0)
    trial = await _trial(
        session, job=job, task=task, submitted_by=OWNER, rewards={"reward": 1}
    )
    trial.finished_at = job.purged_at = datetime.now(UTC)
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()
    response = await client.get(
        "/runs?graded_only=true&include_purged=true", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    assert [row["job_id"] for row in response.json()["items"]] == [str(job.job_id)]
    assert not await session.scalar(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.job_id == job.job_id, job_visible_to(None)
        )
    )
    assert not await task_graded_counts(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), [task]
    )


@pytest.mark.parametrize(
    "record", ["source", "generation", "share", "origin", "preview"]
)
def test_downgrade_retains_every_conversion_record(database_url, record):
    """Refuse destructive rollback before dropping durable records or owner scope."""
    with temporary_migrated_database(
        database_url, purpose="skill2env-retention"
    ) as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        with Session(engine) as session:
            session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
            session.flush()
            source = Skill2EnvSource(
                owner_id=OWNER,
                manifest_digest=SNAPSHOT["manifest_digest"],
                snapshot=SNAPSHOT,
            )
            task = Task(
                org="acme",
                name="retained",
                version=1,
                digest="sha256:" + "c" * 64,
                contributor_id=OWNER,
                title="Retained",
                state=ReviewState.DRAFT,
                visibility=TaskVisibility.PRIVATE,
            )
            if record in ("source", "generation", "origin"):
                session.add(source)
                session.flush()
            if record in ("share", "origin"):
                session.add(task)
                session.flush()
            if record in ("generation", "origin"):
                job_id = uuid4()
                session.add(
                    JobSubmission(
                        job_id=job_id,
                        kind=GENERATION_KIND,
                        submitted_by=OWNER,
                        status=RunStatus.FAILED,
                        environment="docker",
                        max_attempts=1,
                        harbor_job_config={
                            "skill2env": generation_request(job_id, OWNER)
                        },
                    )
                )
                session.flush()
                generation = Skill2EnvGeneration(
                    job_id=job_id,
                    source_id=source.source_id,
                    owner_id=OWNER,
                    idempotency_key=str(uuid4()),
                    options=dict(OPTIONS),
                    stage="failed",
                    candidates=[],
                    error="validation failed",
                )
                session.add(generation)
                session.flush()
            selected = {
                "source": source,
                "generation": generation
                if record in ("generation", "origin")
                else None,
                "share": Skill2EnvShareRequest(
                    owner_id=OWNER, task_id=task.task_id, digest=task.digest
                ),
                "origin": Skill2EnvTaskOrigin(
                    task_id=task.task_id,
                    digest=task.digest,
                    generation_id=generation.generation_id,
                )
                if record == "origin"
                else None,
                "preview": RunPurgePreviewToken(
                    token_sha256="d" * 64,
                    owner_id=OWNER,
                    statuses=["failed"],
                    older_than_days=0,
                    job_ids=[],
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                ),
            }[record]
            session.add(selected)
            session.commit()
        try:
            with pytest.raises(RuntimeError, match="cannot downgrade: Skill2Env"):
                command.downgrade(_alembic_config(url), "d3f4a7b9c015")
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT version_num FROM alembic_version")
                    )
                    == alembic_head()
                )
                assert (
                    connection.scalar(
                        sa.select(sa.func.count()).select_from(selected.__table__)
                    )
                    == 1
                )
                assert "owner_id" in {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(
                        "run_purge_previews"
                    )
                }
        finally:
            engine.dispose()


@pytest.mark.parametrize("path", ["owned", "forks"])
async def test_appends_preserve_benchmark_wide_capacity(
    session, users, monkeypatch, path
):
    """A full benchmark permits duplicate appends and removal, but refuses growth."""
    monkeypatch.setattr(
        custom_benchmarks, "CUSTOM_BENCHMARK_MEMBER_LIMIT", 2, raising=False
    )
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    benchmark = await custom_benchmarks.create_custom_benchmark(session, owner, FIELDS)
    tasks = await _forks(session, OWNER, 3)

    async def append(selected):
        """Exercise both production append paths against the same small boundary."""
        if path == "owned":
            await custom_benchmarks.append_owned_tasks(
                session,
                owner,
                benchmark.benchmark_id,
                [(task.task_id, task.digest) for task in selected],
            )
        else:
            locked = await custom_benchmarks.load_owned(
                session, owner, benchmark.benchmark_id, for_update=True
            )
            await custom_benchmarks.append_forks(session, locked, selected)

    await append(tasks[:2])
    if path == "owned":
        await append(tasks[:2])
    with pytest.raises(custom_benchmarks.CustomBenchmarkInvalid, match="member limit"):
        await append(tasks[2:])
    rows = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask).order_by(CustomBenchmarkTask.ordinal)
        )
    )
    assert [(row.task_id, row.ordinal) for row in rows] == [
        (tasks[0].task_id, 0),
        (tasks[1].task_id, 1),
    ]
    await custom_benchmarks.set_member_order(
        session,
        owner,
        benchmark.benchmark_id,
        [tasks[1].task_id],
        [tasks[0].task_id, tasks[1].task_id],
    )
    await append(tasks[2:])
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(CustomBenchmarkTask)
        )
        == 2
    )


async def test_a_commit_after_a_member_mark_keeps_the_lock_order(session, users):
    """A fork's queued score, then an append that marks, then the request's commit:
    the commit's projection must not ask a score family after the marks."""
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    benchmark = await custom_benchmarks.create_custom_benchmark(session, owner, FIELDS)
    [fork] = await _forks(session, OWNER, 1)
    queued = sa.select(sa.func.count()).where(
        ScoreRefreshQueue.task_org == fork.org, ScoreRefreshQueue.task_name == fork.name
    )
    assert await session.scalar(queued) == 1
    locked = await custom_benchmarks.load_owned(
        session, owner, benchmark.benchmark_id, for_update=True
    )
    await custom_benchmarks.append_forks(session, locked, [fork])
    await session.commit()
    assert await session.scalar(queued) == 0
