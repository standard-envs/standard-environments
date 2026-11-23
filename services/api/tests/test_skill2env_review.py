"""Review regressions at the generated-task trust and owner-deletion boundaries."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from skill2env_support import generated_task

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.db.tables.skill2env import (
    Skill2EnvTaskOrigin,
)
from ge_api.schemas import RunAdmission
from ge_api.services.owned_run_deletion import preview_owned_deletion
from ge_api.services.run_admission import run_readiness
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def owned_trial(session, task, *, purged=False):
    """Create one owner's terminal job and exact-task trial as production writes it."""
    job = JobSubmission(
        submitted_by=task.contributor_id,
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        purged_at=datetime.now(UTC) if purged else None,
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        task_id=task.task_id,
        task_digest=task.digest,
        trial_name="selected",
        task_name=task.qualified_name,
        agent_name="codex",
        submitted_by=task.contributor_id,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return job, trial


async def test_preview_pressure_is_isolated_per_owner(isolated_engine):
    """One owner's previews cannot exhaust another owner's capacity."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import RunPurgePreviewToken, User
    from ge_api.services.run_purge import _consume_preview, _token_sha256
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            User(user_id=owner, role=Role.CONTRIBUTOR)
            for owner in ("dev-contributor", "dev-reviewer")
        )
        await session.flush()
        own = JobSubmission(
            submitted_by="dev-contributor",
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
        )
        other = JobSubmission(
            submitted_by="dev-reviewer",
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
        )
        session.add_all([own, other])
        await session.flush()
        preview = await preview_owned_deletion(session, "dev-reviewer", [other.job_id])
        reviewer_token = _token_sha256(preview["preview_token"])
        await session.commit()
        for _ in range(257):
            await preview_owned_deletion(session, "dev-contributor", [own.job_id])
            await session.commit()
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(RunPurgePreviewToken)
                .where(RunPurgePreviewToken.owner_id == "dev-contributor")
            )
            <= 5
        )
        retained = await session.get(RunPurgePreviewToken, reviewer_token)
        assert retained is not None and retained.owner_id == "dev-reviewer"
        assert retained.job_ids == [other.job_id]
        consumed = await _consume_preview(
            session, preview["preview_token"], owner_id="dev-reviewer"
        )
        assert consumed.job_ids == (other.job_id,)
        assert not await session.scalar(
            sa.select(RunPurgePreviewToken.token_sha256).where(
                RunPurgePreviewToken.token_sha256 == reviewer_token
            )
        )


async def test_direct_bundle_successor_inherits_generated_containment(session, users):
    """A direct successor inherits lineage without a validation receipt."""
    task = await generated_task(session, users)
    successor = Task(
        org=task.org,
        name=task.name,
        version=2,
        digest="sha256:" + "d" * 64,
        title="Edited",
        contributor_id=task.contributor_id,
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(successor)
    await session.flush()
    origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
    assert origin is not None and origin.source_task_id == task.task_id
    assert origin.validated_at is None and origin.security_approved_at is None


async def test_later_database_failure_retains_earlier_purge_audit(
    session, users, tmp_path, monkeypatch
):
    """Later rollback preserves earlier deletion and its durable audit."""
    import ge_api.services.owned_run_deletion as deletion
    from ge_api.db.tables import RunPurge, RunPurgeJobOutcome, TrialReward

    task = await generated_task(session, users)
    first, _ = await owned_trial(session, task)
    second, _ = await owned_trial(session, task)
    # The purge visits jobs in id order, and the ids are random.
    ids = sorted([first.job_id, second.job_id], key=str)
    deleted_files = []

    async def remove_bucket(job, *args):
        """Record irreversible output deletion before the later database failure."""
        deleted_files.append(job.job_id)
        return 3

    async def no_local(*args):
        """Keep byte accounting deterministic while testing transaction durability."""
        return 11

    execute = session.execute

    async def fail_second_delete(statement, *args, **kwargs):
        """Fail result deletion after the second job's files have gone."""
        if (
            len(deleted_files) == 2
            and isinstance(statement, sa.sql.dml.Delete)
            and statement.table.name == TrialReward.__tablename__
        ):
            raise sa.exc.SQLAlchemyError("injected database failure")
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(deletion, "_purge_bucket", remove_bucket)
    monkeypatch.setattr(deletion, "_purge_local", no_local)
    monkeypatch.setattr(session, "execute", fail_second_delete)
    preview = await deletion.preview_owned_deletion(session, task.contributor_id, ids)
    result = await deletion.delete_owned_runs(
        session,
        task.contributor_id,
        preview["preview_token"],
        live_relay_store=None,
        data_root=tmp_path,
    )
    assert result["deleted_job_ids"] == [ids[0]]
    assert result["failed_job_ids"] == [ids[1]]
    rows = list(
        await session.scalars(
            sa.select(RunPurgeJobOutcome).order_by(RunPurgeJobOutcome.purged.desc())
        )
    )
    assert len(rows) == 2 and rows[0].purged and not rows[1].purged
    assert rows[1].failed_step == "database"
    purge = await session.get(RunPurge, UUID(result["purge_id"]))
    assert purge.bucket_objects_deleted == 6 and purge.local_bytes_freed == 22
    assert (await session.get(JobSubmission, ids[0])).purged_at is not None
    assert (await session.get(JobSubmission, ids[1])).purged_at is None


@pytest.mark.parametrize("path", ["insert", "link"])
async def test_direct_successor_cannot_publish_without_review(session, users, path):
    """Insertion and superseded links enforce publication review."""
    from sqlalchemy.exc import DBAPIError

    task = await generated_task(session, users)
    with pytest.raises(DBAPIError, match="security approval"):
        async with session.begin_nested():
            successor = Task(
                org=task.org,
                name=task.name if path == "insert" else "unrelated",
                version=2,
                digest="sha256:" + "e" * 64,
                title="Edited",
                contributor_id=task.contributor_id,
                visibility=TaskVisibility.SHARED,
                state=ReviewState.DRAFT,
            )
            session.add(successor)
            await session.flush()
            if path == "link":
                task.superseded_by_task_id = successor.task_id
                await session.flush()
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1


async def test_linked_private_successor_receives_lineage(session, users):
    """A successor inserted under a different name receives containment when linked."""
    task = await generated_task(session, users)
    successor = Task(
        org=task.org,
        name="renamed",
        version=2,
        digest="sha256:" + "e" * 64,
        title="Edited",
        contributor_id=task.contributor_id,
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.DRAFT,
    )
    session.add(successor)
    await session.flush()
    assert await session.get(Skill2EnvTaskOrigin, successor.task_id) is None
    task.superseded_by_task_id = successor.task_id
    await session.flush()
    origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
    assert origin.source_task_id == task.task_id
    assert origin.validated_at is None and origin.security_approved_at is None


async def test_owner_preview_is_scoped_and_consumed_once_across_sessions(
    isolated_engine, tmp_path, monkeypatch
):
    """An owner token survives a new session and allows one concurrent confirm."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import ge_api.services.owned_run_deletion as deletion
    from ge_api.db.tables import User
    from ge_api.services.run_purge import PreviewExpired, _consume_preview
    from ge_core.ports.identity import Role

    async def no_files(*args):
        """Model asynchronous local deletion without accessing real run files."""
        await asyncio.sleep(0.05)
        return 0

    monkeypatch.setattr(deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(deletion, "_purge_local", no_files)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(
            User(user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Owner")
        )
        await setup.flush()
        job = JobSubmission(
            submitted_by="dev-contributor",
            kind="harbor_run",
            harbor_job_config={},
            status=RunStatus.SUCCEEDED,
        )
        setup.add(job)
        await setup.flush()
        setup.add(Job(job_id=job.job_id, harbor_payload={}))
        await setup.flush()
        job_id = job.job_id
        preview = await deletion.preview_owned_deletion(
            setup, "dev-contributor", [job_id]
        )
        await setup.commit()
    async with factory() as foreign:
        with pytest.raises(ValueError, match="expired"):
            await deletion.delete_owned_runs(
                foreign,
                "dev-reviewer",
                preview["preview_token"],
                live_relay_store=None,
                data_root=tmp_path,
            )
    async with factory() as admin:
        with pytest.raises(PreviewExpired):
            await _consume_preview(admin, preview["preview_token"])

    async def confirm():
        """Use an independent connection, as another API replica would."""
        async with factory() as session:
            try:
                return await deletion.delete_owned_runs(
                    session,
                    "dev-contributor",
                    preview["preview_token"],
                    live_relay_store=None,
                    data_root=tmp_path,
                )
            except ValueError as exc:
                return str(exc)

    results = await asyncio.gather(confirm(), confirm())
    assert sum(isinstance(result, dict) for result in results) == 1
    assert any(
        isinstance(result, str) and "deletion preview expired" in result
        for result in results
    )
    async with factory() as verify:
        assert (await verify.get(JobSubmission, job_id)).purged_at is not None


def test_skill2env_downgrade_refuses_to_remove_generated_lineage(database_url):
    """Rollback cannot erase a generated task's publication containment."""
    import asyncio

    from alembic import command
    from skill2env_support import generated_task
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from test_migrations import _alembic_config, temporary_migrated_database

    from ge_api.db.tables import User
    from ge_core.ports.identity import Role

    with temporary_migrated_database(database_url, purpose="skill2env-rollback") as url:

        async def seed_lineage():
            """Persist the generated task shape used by private portfolio admission."""
            engine = create_async_engine(url)
            try:
                async with async_sessionmaker(engine)() as session:
                    session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
                    await session.flush()
                    await generated_task(session, None)
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(seed_lineage())
        with pytest.raises(
            RuntimeError,
            match="cannot downgrade: Skill2Env records or owner-scoped previews exist",
        ):
            command.downgrade(_alembic_config(url), "3b8d5f2a0c6e")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT count(*) FROM skill2env_task_origins")
                    )
                    == 1
                )
        finally:
            engine.dispose()


@pytest.mark.parametrize("surface", ["listing", "rfq"])
@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_marketplace_writes_refuse_unapproved_generated_tasks(
    session, users, surface, operation
):
    """Direct inserts and reassignment cannot expose an unapproved generated version."""
    from sqlalchemy.exc import DBAPIError

    from ge_api.db.tables import Listing, Rfq, RfqSubmission
    from ge_core.models.market import LicenseKind

    task = await generated_task(session, users)
    ordinary = Task(
        org="ordinary",
        name="reviewed",
        digest="sha256:" + "c" * 64,
        title="Reviewed",
        contributor_id=task.contributor_id,
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.SHARED,
    )
    session.add(ordinary)
    await session.flush()
    if surface == "listing":
        row = Listing(
            task_id=ordinary.task_id,
            contributor_id=task.contributor_id,
            title="Reviewed",
            price_usd_cents=100,
            license=LicenseKind.NON_EXCLUSIVE,
        )
    else:
        rfq = Rfq(
            lab_id="dev-lab",
            title="Review",
            spec_markdown="Review code",
            target_volume=1,
            price_band_min_usd_cents=0,
            price_band_max_usd_cents=100,
        )
        session.add(rfq)
        await session.flush()
        row = RfqSubmission(
            rfq_id=rfq.rfq_id,
            contributor_id=task.contributor_id,
            task_id=ordinary.task_id,
        )
    if operation == "update":
        session.add(row)
        await session.flush()
    with pytest.raises(DBAPIError, match="security approval"):
        async with session.begin_nested():
            row.task_id = task.task_id
            session.add(row)
            await session.flush()


@pytest.mark.parametrize("visibility", [TaskVisibility.PRIVATE, TaskVisibility.SHARED])
async def test_revision_successor_preserves_generated_lineage(
    session, users, visibility
):
    """A revision of a generated base stays contained even when renamed."""
    from sqlalchemy.exc import DBAPIError

    from ge_api.db.tables import DraftRevision, TaskDraft

    task = await generated_task(session, users)
    revision_id, draft_id = uuid4(), uuid4()
    digest = "sha256:" + "e" * 64
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=task.contributor_id,
        org="renamed",
        name="revision",
        base_task_id=task.task_id,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        sequence=1,
        harbor_digest=digest,
        manifest_digest="sha256:" + "d" * 64,
        created_by=task.contributor_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    successor = Task(
        org=draft.org,
        name=draft.name,
        title="Revision",
        digest=digest,
        archive_digest=revision.manifest_digest,
        source_draft_revision_id=revision_id,
        contributor_id=task.contributor_id,
        visibility=visibility,
        state=ReviewState.DRAFT,
    )
    if visibility is TaskVisibility.SHARED:
        with pytest.raises(DBAPIError, match="security approval"):
            async with session.begin_nested():
                session.add(successor)
                await session.flush()
    else:
        session.add(successor)
        await session.flush()
        origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
        assert origin.source_task_id == task.task_id
        assert origin.validated_at is None and origin.security_approved_at is None
        await session.refresh(successor)
        assert successor.generated_origin == "unapproved"
        readiness = (await run_readiness(session, [successor]))[successor.task_id]
        assert not readiness.runnable
        assert readiness.admission is RunAdmission.NEEDS_REVALIDATION


def test_unused_skill2env_schema_roundtrip_removes_all_guards(database_url):
    """An unused schema can roll back without leaving publication functions behind."""
    from alembic import command
    from test_migrations import _alembic_config, temporary_migrated_database

    with temporary_migrated_database(
        database_url, purpose="skill2env-roundtrip"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "3b8d5f2a0c6e")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as connection:
                assert not connection.scalar(
                    sa.text(
                        "SELECT EXISTS(SELECT 1 FROM pg_proc WHERE proname IN "
                        "('guard_skill2env_task', 'guard_skill2env_exposure'))"
                    )
                )
        finally:
            engine.dispose()
        command.upgrade(config, "head")
