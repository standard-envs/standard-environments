"""Real PostgreSQL parity for the readers that switch to the task's origin mark."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _group, _trial
from skill2env_support import add_generation

from ge_api.db.tables import JobSubmission, RunGroup, Skill2EnvTaskOrigin, Task, Trial
from ge_api.schemas import RunAdmission
from ge_api.services.benchmark_access import unapproved_group
from ge_api.services.benchmark_sharing import require_approved_members
from ge_api.services.custom_benchmarks import CustomBenchmarkInvalid
from ge_api.services.forks import fork_state
from ge_api.services.generated_task_receipts import (
    runnable_generated_tasks,
    runtime_validated_tasks,
)
from ge_api.services.owner_trust import TrustRefused, trust_task
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.run_visibility import _not_unreviewed_or_draft
from ge_api.services.task_access import public_member, unapproved_origin
from ge_api.services.visibility import (
    VisibilityForbidden,
    _require_security_approval,
    _trial_on,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("mark", [None, "approved", "unapproved"])
async def test_mark_readers_match_the_retained_origin(
    session, users, bundle_storage, mark
) -> None:
    """Compare all three marks with their historical origin on the same rows."""
    benchmark, (task, parent) = await _benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = OWNER
    task.visibility = TaskVisibility.PRIVATE
    parent.state = ReviewState.ACCEPTED
    task.runtime_verifier_environment_mode = "shared"
    task.runtime_has_explicit_steps = False
    task.runtime_image_references = []
    if mark is not None:
        generation = await add_generation(session, OWNER)
        task.generated_origin = mark
        session.add(
            Skill2EnvTaskOrigin(
                task_id=task.task_id,
                digest=task.digest,
                generation_id=generation.generation_id,
                security_approved_at=datetime.now(UTC) if mark == "approved" else None,
            )
        )
    await session.flush()
    old_origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    has_origin = old_origin is not None
    unapproved = has_origin and old_origin.security_approved_at is None

    task_access = (
        await session.execute(
            sa.select(
                unapproved_origin(Task.task_id), public_member(Task.task_id)
            ).where(Task.task_id == task.task_id)
        )
    ).one()
    assert tuple(task_access) == (unapproved, not unapproved)

    group = await _group(session, benchmark, [task])
    job, trial = await _trial(session, group, task)
    assert (
        await session.scalar(
            sa.select(unapproved_group()).where(RunGroup.group_id == group.group_id)
        )
    ) is unapproved
    assert (
        await session.scalar(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == job.job_id, *_not_unreviewed_or_draft()
            )
        )
    ) == (None if unapproved else job.job_id)
    assert (
        await session.scalar(
            sa.select(Trial.trial_id).where(
                Trial.trial_id == trial.trial_id, _trial_on(sa.true())
            )
        )
    ) == (None if unapproved else trial.trial_id)

    if unapproved:
        with pytest.raises(CustomBenchmarkInvalid, match="require security approval"):
            await require_approved_members(session, benchmark.benchmark_id)
        with pytest.raises(VisibilityForbidden, match="requires a security approval"):
            await _require_security_approval(session, task.task_id)
    else:
        await require_approved_members(session, benchmark.benchmark_id)
        await _require_security_approval(session, task.task_id)

    assert (
        await session.scalar(
            sa.select(admitted_by_columns()).where(Task.task_id == task.task_id)
        )
    ) is (not has_origin)
    readiness = (await run_readiness(session, [task]))[task.task_id]
    assert readiness.runnable is (not has_origin)
    assert readiness.admission is (
        RunAdmission.NEEDS_REVALIDATION if has_origin else RunAdmission.IMAGE
    )
    subject = (task.task_id, task.digest)
    assert await runnable_generated_tasks(session, bundle_storage, [subject]) == (
        {subject: False} if has_origin else {}
    )
    if old_origin is not None:
        old_origin.evidence_digest = "sha256:" + "1" * 64
        old_origin.validated_at = datetime.now(UTC)
        await session.flush()
        readiness = (await run_readiness(session, [task]))[task.task_id]
        assert readiness.runnable
        assert readiness.admission is RunAdmission.GENERATED
        assert await runnable_generated_tasks(session, bundle_storage, [subject]) == {
            subject: True
        }
    assert fork_state(task, parent) == (
        ReviewState.DRAFT if has_origin else ReviewState.ACCEPTED
    )
    reason = "Skill2Env-generated" if has_origin else "failed the server's schema"
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    with pytest.raises(TrustRefused, match=reason):
        await trust_task(session, bundle_storage, task, owner, {})


async def test_approved_mark_without_origin_blocks_accepted_fallback(
    session, users
) -> None:
    """A marked accepted task with no retained origin stays blocked."""
    _benchmark_row, (task,) = await _benchmark(session, count=1)
    task.state = ReviewState.ACCEPTED
    task.generated_origin = "approved"
    await session.flush()

    assert task.archive_digest is not None
    assert await session.get(Skill2EnvTaskOrigin, task.task_id) is None
    subject = (task.task_id, task.digest)
    readiness = (await run_readiness(session, [task]))[task.task_id]
    assert readiness.runnable is False
    assert readiness.admission is RunAdmission.NEEDS_REVALIDATION
    assert await runtime_validated_tasks(session, [subject]) == {subject: False}
