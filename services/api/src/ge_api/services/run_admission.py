"""Whether a task version may run: the source-build rule a launch applies, and the same
rule read ahead of a launch for every task row (`TaskRead.run_readiness`)."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Skill2EnvTaskOrigin, Task, ValidityGateResult
from ge_api.schemas import RunAdmission, RunReadinessRead
from ge_api.services.owner_trust import TRUSTABLE_VISIBILITY, owner_trusted_tasks
from ge_core.models.review import ReviewState

#: The only `runtime_image_policy` value; such a version builds its images on demand.
ON_DEMAND = "on_demand"


def source_build_admitted(state: ReviewState, trusted_runtime: bool) -> bool:
    """Whether a version may build its own images: accepted in review, or trusted at
    runtime by its author's receipt or its Skill2Env receipts."""
    return state is ReviewState.ACCEPTED or trusted_runtime


def _generated(origin: Skill2EnvTaskOrigin, task: Task) -> RunReadinessRead:
    """A Skill2Env version's readiness from its receipts alone."""
    # Not verified against the evidence blob: that is one storage read per listed row,
    # so a creation-only receipt reads runnable with a reason, and the launch verifies
    # the blob (`runnable_generated_tasks`) before it admits the run.
    if origin.digest == task.digest and origin.evidence_digest is not None:
        if origin.validated_at is not None:
            return RunReadinessRead(runnable=True, admission=RunAdmission.GENERATED)
        return RunReadinessRead(
            runnable=True,
            admission=RunAdmission.GENERATED,
            reason="its first run is admitted on the creation receipt, read at launch",
        )
    return RunReadinessRead(
        runnable=False,
        admission=RunAdmission.NEEDS_REVALIDATION,
        reason="a generated version that changed since its receipt needs revalidation",
    )


def _runtime_indexed(task: Task) -> bool:
    """Whether the index read the version's runtime; a launch reopens the bundle of
    one it did not, so a missing image policy proves nothing there."""
    return (
        task.runtime_verifier_environment_mode is not None
        and task.runtime_has_explicit_steps is not None
        and task.runtime_image_references is not None
    )


async def run_readiness(
    session: AsyncSession, tasks: Sequence[Task]
) -> dict[UUID, RunReadinessRead]:
    """Each version's admission, from its columns and two batched receipt reads; lane
    readiness (quota, published images, gateway reach) stays with the launch."""
    if not tasks:
        return {}
    versions = [(task.task_id, task.digest) for task in tasks]
    trusted = await owner_trusted_tasks(session, versions)
    origins = {
        origin.task_id: origin
        for origin in await session.scalars(
            sa.select(Skill2EnvTaskOrigin).where(
                Skill2EnvTaskOrigin.task_id.in_([task.task_id for task in tasks])
            )
        )
    }
    # Trust refuses a version that failed the schema check, so it is not offered.
    schema_valid = set(
        await session.scalars(
            sa.select(ValidityGateResult.task_id).where(
                ValidityGateResult.task_id.in_([task.task_id for task in tasks]),
                ValidityGateResult.schema_valid.is_(True),
            )
        )
    )
    readiness: dict[UUID, RunReadinessRead] = {}
    for task in tasks:
        origin = origins.get(task.task_id)
        if task.archive_digest is None:
            read = RunReadinessRead(
                runnable=False,
                admission=RunAdmission.NO_BUNDLE,
                reason="the version has no stored bundle to run",
            )
        elif origin is not None:
            read = _generated(origin, task)
        elif task.runtime_image_policy != ON_DEMAND and _runtime_indexed(task):
            read = RunReadinessRead(runnable=True, admission=RunAdmission.IMAGE)
        elif task.state is ReviewState.ACCEPTED:
            read = RunReadinessRead(runnable=True, admission=RunAdmission.ACCEPTED)
        elif source_build_admitted(task.state, task.task_id in trusted):
            read = RunReadinessRead(runnable=True, admission=RunAdmission.TRUSTED)
        elif task.runtime_image_policy != ON_DEMAND:
            read = RunReadinessRead(
                runnable=True,
                admission=RunAdmission.UNINDEXED,
                reason="its runtime is not indexed: the launch reads its bundle and "
                "refuses an on-demand build that is not accepted or trusted",
            )
        elif task.visibility in TRUSTABLE_VISIBILITY and task.task_id in schema_valid:
            # Trust's bundle check is left to the call: it reads the bundle against
            # the approved bases as they stand then, which an index-time flag would let
            # go stale, and a list read stays free of storage reads (launches check it).
            read = RunReadinessRead(
                runnable=False,
                admission=RunAdmission.NEEDS_TRUST,
                reason="it builds its images on demand: its author trusts this "
                "version with ge push --trust, which also checks its image sources "
                "against the approved bases, or it passes review",
                can_trust=True,
            )
        elif task.visibility in TRUSTABLE_VISIBILITY:
            read = RunReadinessRead(
                runnable=False,
                admission=RunAdmission.NEEDS_TRUST,
                reason="it builds its images on demand and failed the server's schema "
                "check, so its author fixes and re-pushes it before trusting it",
            )
        else:
            read = RunReadinessRead(
                runnable=False,
                admission=RunAdmission.NEEDS_REVIEW,
                reason="it builds its images on demand and runs once review accepts it",
            )
        readiness[task.task_id] = read
    return readiness
