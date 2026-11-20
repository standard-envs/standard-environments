"""Database invariants for gating an immutable authoring revision."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

import ge_api.db.tables as db_tables
from ge_api.db.tables import DraftRevision, JobSubmission, Task, TaskDraft
from ge_core.models.task import TaskVisibility

DIGEST_A = "sha256:" + "a1" * 32
DIGEST_B = "sha256:" + "b2" * 32
DIGEST_C = "sha256:" + "c3" * 32
DIGEST_D = "sha256:" + "d4" * 32


@asynccontextmanager
async def _rejected(session, *sqlstates: str):
    """Keep an expected PostgreSQL rejection from aborting the outer fixture."""
    savepoint = await session.begin_nested()
    try:
        yield
    except (IntegrityError, DBAPIError) as exc:
        assert getattr(exc.orig, "sqlstate", None) in sqlstates, str(exc)
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected PostgreSQL to reject the write")


async def _task(session, *, digest: str = DIGEST_A) -> Task:
    task = Task(
        org="acme",
        name=f"task-{uuid4().hex}",
        version=1,
        digest=digest,
        contributor_id="dev-contributor",
        title="Task gate subject",
        domain="office",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    return task


async def _promoted_task(session, revision: DraftRevision) -> Task:
    task = Task(
        org="acme",
        name=f"promoted-{uuid4().hex}",
        version=1,
        digest=revision.harbor_digest,
        archive_digest=revision.manifest_digest,
        source_draft_revision_id=revision.revision_id,
        contributor_id="dev-contributor",
        title="Promoted draft gate subject",
        domain="office",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    return task


async def _revision(
    session, *, harbor_digest: str = DIGEST_A
) -> tuple[TaskDraft, DraftRevision]:
    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id="dev-contributor",
        org="acme",
        name=f"draft-{uuid4().hex}",
        base_task_id=None,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest="sha256:" + uuid4().hex * 2,
        harbor_digest=harbor_digest,
        created_by="dev-contributor",
    )
    session.add_all([draft, revision])
    await session.flush()
    return draft, revision


async def _job(session) -> JobSubmission:
    job = JobSubmission(harbor_job_config={})
    session.add(job)
    await session.flush()
    return job


async def _insert_run(
    session,
    *,
    job_id: UUID,
    digest: str,
    task_id: UUID | None = None,
    revision_id: UUID | None = None,
) -> None:
    await session.execute(
        sa.text(
            "INSERT INTO validity_gate_runs "
            "(job_id, task_id, draft_revision_id, digest, rung) "
            "VALUES (:job_id, :task_id, :revision_id, :digest, 'nop')"
        ),
        {
            "job_id": job_id,
            "task_id": task_id,
            "revision_id": revision_id,
            "digest": digest,
        },
    )


async def _insert_history(
    session,
    *,
    digest: str,
    task_id: UUID | None = None,
    revision_id: UUID | None = None,
    outcome: str = "nop_positive",
) -> UUID:
    history_id = uuid4()
    await session.execute(
        sa.text(
            "INSERT INTO gate_history "
            "(history_id, digest, task_id, draft_revision_id, checked_at, outcome, "
            "canary_present, schema_valid, quality_check_passed, n_rungs) "
            "VALUES (:history_id, :digest, :task_id, :revision_id, :checked_at, "
            ":outcome, true, true, true, 1)"
        ),
        {
            "history_id": history_id,
            "digest": digest,
            "task_id": task_id,
            "revision_id": revision_id,
            "checked_at": datetime.now(UTC),
            "outcome": outcome,
        },
    )
    return history_id


async def _insert_rung(session, *, history_id: UUID, job_id: UUID) -> UUID:
    history_rung_id = uuid4()
    await session.execute(
        sa.text(
            "INSERT INTO gate_history_rungs "
            "(history_rung_id, history_id, rung, job_id, reward, exceptions, n_trials) "
            "VALUES (:history_rung_id, :history_id, 'nop', :job_id, 0.5, 0, 0)"
        ),
        {
            "history_rung_id": history_rung_id,
            "history_id": history_id,
            "job_id": job_id,
        },
    )
    return history_rung_id


async def test_gate_subject_schema_is_explicit_and_revision_digest_bound(
    session,
) -> None:
    evidence_trigger = await session.scalar(
        sa.text(
            "SELECT pg_get_functiondef("
            "'preserve_draft_quality_evidence()'::regprocedure)"
        )
    )
    assert evidence_trigger is not None
    normalized_trigger = evidence_trigger.lower()
    assert "for update" in normalized_trigger
    assert "to_jsonb(new)->>'job_id'" in normalized_trigger
    assert "select job_id from trials" in normalized_trigger
    columns = {
        (table, column): nullable
        for table, column, nullable in await session.execute(
            sa.text(
                "SELECT table_name, column_name, is_nullable "
                "FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name IN ('validity_gate_runs', 'gate_history') "
                "AND column_name IN ('task_id', 'draft_revision_id')"
            )
        )
    }
    assert columns == {
        ("validity_gate_runs", "task_id"): "YES",
        ("validity_gate_runs", "draft_revision_id"): "YES",
        ("gate_history", "task_id"): "YES",
        ("gate_history", "draft_revision_id"): "YES",
    }

    constraints = {}
    for table in ("validity_gate_runs", "gate_history"):
        constraints[table] = set(
            await session.scalars(
                sa.text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = CAST(:table AS regclass)"
                ),
                {"table": table},
            )
        )
    validity_gate_definitions = constraints["validity_gate_runs"]
    assert any(
        "num_nonnulls(task_id, draft_revision_id) = 1" in definition
        for definition in validity_gate_definitions
    )
    history_definitions = constraints["gate_history"]
    assert any(
        "num_nonnulls(task_id, draft_revision_id) >= 1" in definition
        and "num_nonnulls(task_id, draft_revision_id) <= 2" in definition
        for definition in history_definitions
    )
    for table, definitions in constraints.items():
        assert any(
            "FOREIGN KEY (draft_revision_id, digest)" in definition
            and "draft_revisions(revision_id, harbor_digest)" in definition
            for definition in definitions
        ), f"{table} does not bind the revision to its Harbor digest"
        assert any(
            "FOREIGN KEY (task_id, digest)" in definition
            and "tasks(task_id, digest)" in definition
            for definition in definitions
        ), f"{table} does not bind the task to its Harbor digest"

    task_uniques = set(
        await session.scalars(
            sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'tasks'::regclass AND contype = 'u'"
            )
        )
    )
    assert any("UNIQUE (task_id, digest)" in definition for definition in task_uniques)

    revision_uniques = set(
        await session.scalars(
            sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'draft_revisions'::regclass AND contype = 'u'"
            )
        )
    )
    assert any(
        "UNIQUE (revision_id, harbor_digest)" in definition
        for definition in revision_uniques
    )


async def test_draft_gate_result_model_parallels_task_gate_projection(session) -> None:
    assert hasattr(db_tables, "DraftRevisionGateResult")
    draft_result = db_tables.DraftRevisionGateResult
    assert draft_result.__tablename__ == "draft_revision_gate_results"

    task_columns = set(db_tables.ValidityGateResult.__table__.columns.keys())
    draft_columns = set(draft_result.__table__.columns.keys())
    assert task_columns - {"task_id"} == draft_columns - {
        "revision_id",
        "quality_check_job_id",
        "harbor_checks_job_id",
    }
    assert draft_columns - {"revision_id"} - task_columns == {
        "quality_check_job_id",
        "harbor_checks_job_id",
    }
    assert draft_result.__table__.c.revision_id.primary_key
    assert draft_result.__table__.c.passed.computed is not None

    present = await session.scalar(
        sa.text("SELECT to_regclass('public.draft_revision_gate_results') IS NOT NULL")
    )
    assert present is True


@pytest.mark.parametrize("table", ["validity_gate_runs", "gate_history"])
@pytest.mark.parametrize("subject_shape", ["neither", "both"])
async def test_gate_rows_require_exactly_one_subject(
    session, users, table: str, subject_shape: str
) -> None:
    task = await _task(session)
    _, revision = await _revision(session)
    task_id = task.task_id if subject_shape == "both" else None
    revision_id = revision.revision_id if subject_shape == "both" else None

    if table == "gate_history" and subject_shape == "both":
        async with _rejected(session, "23000"):
            await _insert_history(
                session,
                task_id=task_id,
                revision_id=revision_id,
                digest=DIGEST_A,
            )
        return

    async with _rejected(session, "23514"):
        if table == "validity_gate_runs":
            job = await _job(session)
            await _insert_run(
                session,
                job_id=job.job_id,
                task_id=task_id,
                revision_id=revision_id,
                digest=DIGEST_A,
            )
        else:
            await _insert_history(
                session,
                task_id=task_id,
                revision_id=revision_id,
                digest=DIGEST_A,
            )


@pytest.mark.parametrize("table", ["validity_gate_runs", "gate_history"])
async def test_draft_gate_rows_reject_a_forged_revision_digest(
    session, users, table: str
) -> None:
    _, revision = await _revision(session, harbor_digest=DIGEST_A)

    async with _rejected(session, "23503"):
        if table == "validity_gate_runs":
            job = await _job(session)
            await _insert_run(
                session,
                job_id=job.job_id,
                revision_id=revision.revision_id,
                digest=DIGEST_B,
            )
        else:
            await _insert_history(
                session,
                revision_id=revision.revision_id,
                digest=DIGEST_B,
            )


@pytest.mark.parametrize("table", ["validity_gate_runs", "gate_history"])
async def test_task_gate_rows_reject_a_forged_task_digest(
    session, users, table: str
) -> None:
    task = await _task(session, digest=DIGEST_A)
    await _task(session, digest=DIGEST_B)

    async with _rejected(session, "23503"):
        if table == "validity_gate_runs":
            job = await _job(session)
            await _insert_run(
                session,
                job_id=job.job_id,
                task_id=task.task_id,
                digest=DIGEST_B,
            )
        else:
            await _insert_history(
                session,
                task_id=task.task_id,
                digest=DIGEST_B,
            )


async def test_gate_history_rung_and_run_must_name_the_same_revision(
    session, users
) -> None:
    _, run_revision = await _revision(session, harbor_digest=DIGEST_A)
    _, history_revision = await _revision(session, harbor_digest=DIGEST_A)
    job = await _job(session)
    await _insert_run(
        session,
        job_id=job.job_id,
        revision_id=run_revision.revision_id,
        digest=DIGEST_A,
    )
    history_id = await _insert_history(
        session,
        revision_id=history_revision.revision_id,
        digest=DIGEST_A,
    )

    async with _rejected(session, "23503"):
        await _insert_rung(session, history_id=history_id, job_id=job.job_id)


async def test_draft_gate_result_binds_exact_revision_digest_and_history(
    session, users
) -> None:
    _, evidenced_revision = await _revision(session, harbor_digest=DIGEST_A)
    _, other_revision = await _revision(session, harbor_digest=DIGEST_A)
    history_id = await _insert_history(
        session,
        revision_id=evidenced_revision.revision_id,
        digest=DIGEST_A,
    )

    async with _rejected(session, "23503"):
        await session.execute(
            sa.text(
                "INSERT INTO draft_revision_gate_results "
                "(revision_id, digest, evidence_history_id) "
                "VALUES (:revision_id, :digest, :history_id)"
            ),
            {
                "revision_id": other_revision.revision_id,
                "digest": DIGEST_A,
                "history_id": history_id,
            },
        )

    async with _rejected(session, "23503"):
        await session.execute(
            sa.text(
                "INSERT INTO draft_revision_gate_results (revision_id, digest) "
                "VALUES (:revision_id, :digest)"
            ),
            {"revision_id": evidenced_revision.revision_id, "digest": DIGEST_B},
        )


async def test_existing_task_gate_path_remains_valid(session, users) -> None:
    task = await _task(session, digest=DIGEST_A)
    job = await _job(session)
    await _insert_run(
        session, job_id=job.job_id, task_id=task.task_id, digest=task.digest
    )
    history_id = await _insert_history(
        session, task_id=task.task_id, digest=task.digest
    )
    await _insert_rung(session, history_id=history_id, job_id=job.job_id)

    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))


async def test_draft_gate_evidence_keeps_history_and_subject_identity_immutable(
    session, users
) -> None:
    _, revision = await _revision(session, harbor_digest=DIGEST_A)
    _, other_revision = await _revision(session, harbor_digest=DIGEST_A)
    job = await _job(session)
    await _insert_run(
        session,
        job_id=job.job_id,
        revision_id=revision.revision_id,
        digest=DIGEST_A,
    )
    history_id = await _insert_history(
        session, revision_id=revision.revision_id, digest=DIGEST_A
    )
    await _insert_rung(session, history_id=history_id, job_id=job.job_id)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))

    async with _rejected(session, "23000"):
        await session.execute(
            sa.text(
                "UPDATE gate_history SET quality_check_notes = 'rewritten' "
                "WHERE history_id = :history_id"
            ),
            {"history_id": history_id},
        )

    async with _rejected(session, "23000"):
        await session.execute(
            sa.text(
                "UPDATE validity_gate_runs SET draft_revision_id = :revision_id "
                "WHERE job_id = :job_id"
            ),
            {"revision_id": other_revision.revision_id, "job_id": job.job_id},
        )

    async with _rejected(session, "P0001"):
        await session.execute(
            sa.text(
                "UPDATE draft_revisions SET manifest_digest = :digest "
                "WHERE revision_id = :revision_id"
            ),
            {"digest": DIGEST_B, "revision_id": revision.revision_id},
        )


async def test_gate_history_allows_only_exact_passing_draft_promotion(
    session, users
) -> None:
    """Raw writes can add ordinary subjects but only seal a passing draft once."""
    task = await _task(session)
    _, revision = await _revision(session, harbor_digest=DIGEST_B)
    await _insert_history(session, task_id=task.task_id, digest=task.digest)
    history_id = await _insert_history(
        session,
        revision_id=revision.revision_id,
        digest=revision.harbor_digest,
        outcome="passing",
    )
    promoted = await _promoted_task(session, revision)

    await session.execute(
        sa.text(
            "UPDATE gate_history SET task_id = :task_id WHERE history_id = :history_id"
        ),
        {"task_id": promoted.task_id, "history_id": history_id},
    )

    second_history_id = await _insert_history(
        session,
        revision_id=revision.revision_id,
        digest=revision.harbor_digest,
        outcome="passing",
    )
    async with _rejected(session, "23505"):
        await session.execute(
            sa.text(
                "UPDATE gate_history SET task_id = :task_id "
                "WHERE history_id = :history_id"
            ),
            {"task_id": promoted.task_id, "history_id": second_history_id},
        )

    for statement in (
        "UPDATE gate_history SET history_id = :other_history_id "
        "WHERE history_id = :history_id",
        "UPDATE gate_history SET task_id = NULL WHERE history_id = :history_id",
        "UPDATE gate_history SET checked_at = now() WHERE history_id = :history_id",
        "DELETE FROM gate_history WHERE history_id = :history_id",
    ):
        async with _rejected(session, "23000"):
            await session.execute(
                sa.text(statement),
                {"history_id": history_id, "other_history_id": uuid4()},
            )

    _, forged_revision = await _revision(session, harbor_digest=DIGEST_C)

    def forged(digest: str) -> Task:
        """A version naming the forged revision, stored with the first revision's
        manifest."""
        return Task(
            org="acme",
            name=f"forged-source-{uuid4().hex}",
            version=1,
            digest=digest,
            archive_digest=revision.manifest_digest,
            source_draft_revision_id=forged_revision.revision_id,
            contributor_id="dev-contributor",
            title="Forged promoted source",
            domain="office",
            visibility=TaskVisibility.PRIVATE,
        )

    async with _rejected(session, "23503"):
        session.add(forged(DIGEST_D))
        await session.flush()
    # A fork update may store other modes for a draft's Harbor content, so the row is
    # allowed, but its revision's passing gate run is not promoted onto that manifest.
    other_manifest = forged(forged_revision.harbor_digest)
    session.add(other_manifest)
    await session.flush()
    forged_history_id = await _insert_history(
        session,
        revision_id=forged_revision.revision_id,
        digest=forged_revision.harbor_digest,
        outcome="passing",
    )
    async with _rejected(session, "23000"):
        await session.execute(
            sa.text(
                "UPDATE gate_history SET task_id = :task_id "
                "WHERE history_id = :history_id"
            ),
            {"task_id": other_manifest.task_id, "history_id": forged_history_id},
        )

    _, nonpassing_revision = await _revision(session, harbor_digest=DIGEST_D)
    nonpassing_history_id = await _insert_history(
        session,
        revision_id=nonpassing_revision.revision_id,
        digest=nonpassing_revision.harbor_digest,
    )
    nonpassing_task = await _promoted_task(session, nonpassing_revision)
    async with _rejected(session, "23000"):
        await session.execute(
            sa.text(
                "UPDATE gate_history SET task_id = :task_id "
                "WHERE history_id = :history_id"
            ),
            {"task_id": nonpassing_task.task_id, "history_id": nonpassing_history_id},
        )
