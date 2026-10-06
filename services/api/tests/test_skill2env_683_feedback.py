"""Exercise retained history, approved visibility and revalidation ownership."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_migrations import _alembic_config
from test_runs_surface import _run, _stats, _trial
from test_skill2env_fork_feedback import _accepted_parent

from ge_api.db.tables import (
    JobSubmission,
    Skill2EnvGeneration,
    Skill2EnvShareRequest,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    User,
)
from ge_api.db.tables.run_purges import RunPurgePreviewToken
from ge_api.services.forks import fork_task
from ge_api.services.run_visibility import job_visible_to, task_graded_run_count
from ge_api.services.skill2env import (
    Skill2EnvRefused,
    submit_generation,
    submit_revalidation,
)
from ge_api.services.visibility import public_task_trial_clause
from ge_api.testing import as_user, temporary_migrated_database
from ge_core.config import GcpBatchSettings, Settings, Skill2EnvSettings
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.plugins.skill2env.contracts import (
    GENERATION_KIND,
    GenerationInput,
    GenerationOptions,
    SkillSource,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


@pytest.mark.parametrize("actor", [OWNER, STRANGER])
async def test_revalidation_refuses_foreign_source_before_enqueueing(
    session, users, bundle_storage, tmp_path, actor
):
    """An owned fork can revalidate only when its immutable source has that owner."""
    parent = await _accepted_parent(
        session, bundle_storage, tmp_path, "revalidation-parent", generated=True
    )
    parent.visibility = TaskVisibility.LISTED
    await session.flush()
    fork = (
        await fork_task(
            session,
            bundle_storage,
            Principal(user_id=actor, role=Role.CONTRIBUTOR),
            parent,
            name="owned-fork",
        )
    ).task
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    if actor == STRANGER:
        with pytest.raises(Skill2EnvRefused, match="source.*owner"):
            await submit_revalidation(session, fork, Settings())
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == before
        )
    else:
        generation = await submit_revalidation(session, fork, Settings())
        job = await session.get(JobSubmission, generation.job_id)
        source = await session.get(Skill2EnvSource, generation.source_id)
        assert source.owner_id == generation.owner_id == actor
        assert job.status is RunStatus.PENDING and not job.credentials


@pytest.mark.parametrize(
    "visibility",
    [TaskVisibility.PRIVATE, TaskVisibility.LISTED, TaskVisibility.BENCHMARK],
)
async def test_approved_generated_runs_follow_task_visibility(
    session, users, bundle_storage, tmp_path, visibility
):
    """Approval permits ordinary public run rules without exposing private tasks."""
    task = await _accepted_parent(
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
    task = await _accepted_parent(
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
    assert (
        await session.scalar(
            sa.select(
                task_graded_run_count(Principal(user_id=OWNER, role=Role.CONTRIBUTOR))
            )
            .select_from(Task)
            .where(Task.task_id == task.task_id)
        )
        == 0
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
            snapshot = SkillSource(
                source_kind="upload",
                skill_path="sample/SKILL.md",
                name="sample",
                manifest_digest="sha256:" + "a" * 64,
                bundle_digest="b" * 64,
                file_count=1,
                size_bytes=6,
            )
            source = Skill2EnvSource(
                owner_id=OWNER,
                manifest_digest=snapshot.manifest_digest,
                snapshot=snapshot.model_dump(mode="json"),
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
                request = GenerationInput(
                    job_id=uuid4(), owner_id=OWNER, source=snapshot
                )
                session.add(
                    JobSubmission(
                        job_id=request.job_id,
                        kind=GENERATION_KIND,
                        submitted_by=OWNER,
                        status=RunStatus.FAILED,
                        environment="docker",
                        max_attempts=1,
                        harbor_job_config={
                            "skill2env": request.model_dump(mode="json")
                        },
                    )
                )
                session.flush()
                generation = Skill2EnvGeneration(
                    job_id=request.job_id,
                    source_id=source.source_id,
                    owner_id=OWNER,
                    idempotency_key=str(uuid4()),
                    options=request.options.model_dump(mode="json"),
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
                    == "2ea34cde8901"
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


@pytest.mark.parametrize(
    "sidecar", [None, "registry.example/egress@sha256:" + "e" * 64]
)
async def test_local_admission_uses_configured_egress_sidecar(
    session, users, bundle_storage, tmp_path, sidecar
):
    """Pinned local deployments reach credential admission; unpinned ones refuse."""
    task = await _accepted_parent(
        session, bundle_storage, tmp_path, "local-admission", generated=True
    )
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    parent = await session.get(Skill2EnvGeneration, origin.generation_id)
    settings = Settings(
        skill2env=Skill2EnvSettings(
            enabled=True,
            backend="docker",
            codex_image="registry.example/codex@sha256:" + "f" * 64,
            isolation_policy_version="1",
        ),
        gcpbatch=GcpBatchSettings(egress_sidecar_image=sidecar),
    )
    expected = "usable saved Codex" if sidecar else "egress_sidecar_image"
    with pytest.raises(Skill2EnvRefused, match=expected):
        await submit_generation(
            session,
            owner_id=OWNER,
            source_id=parent.source_id,
            credential_id=uuid4(),
            options=GenerationOptions(),
            idempotency_key=str(uuid4()),
            settings=settings,
            catalogs=None,
            secrets=None,
        )
