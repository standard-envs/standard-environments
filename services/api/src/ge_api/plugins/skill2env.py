"""GE persistence and credential handlers for the bundled Skill2Env plugin."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_api.db.tables.skill2env import Skill2EnvGeneration
from ge_api.plugins.registry import JobPluginLifecycle
from ge_api.services import skill2env
from ge_core.adapters.factory import Services
from ge_core.models.credential import CredentialShapeRejected
from ge_core.plugins.skill2env.contracts import GenerationResult
from ge_core.plugins.skill2env.plugin import PLUGIN
from ge_core.ports.runner import JobRunner, RunHandle, RunStatus
from ge_core.scrubber import CredentialTooShort

logger = logging.getLogger(__name__)


async def prepare(
    session: AsyncSession, services: Services, job: JobSubmission
) -> None:
    """Recover the admitted request through the existing ownership checks."""
    await skill2env.prepare_generation(session, services.storage, job)


async def checkpoint(
    session: AsyncSession, job: JobSubmission, current: RunHandle
) -> None:
    """Expose the runner's current phase without overwriting completed generations."""
    if not current.external_ref:
        return
    snapshot = json.loads(current.external_ref)
    if snapshot.get("job_id") != str(job.job_id) or snapshot.get("phase") not in (
        "generation",
        "validation",
    ):
        raise ValueError("conversion progress identity or phase mismatch")
    phase = snapshot["phase"]
    stage = "importing" if current.status is RunStatus.SUCCEEDED else phase
    await session.execute(
        sa.update(Skill2EnvGeneration)
        .where(
            Skill2EnvGeneration.job_id == job.job_id,
            Skill2EnvGeneration.completed_at.is_(None),
        )
        .values(stage=stage, updated_at=datetime.now(UTC))
    )


async def complete(
    session: AsyncSession,
    services: Services,
    job: JobSubmission,
    status: RunStatus,
    result: dict[str, Any],
) -> None:
    """Import only successful, trusted exact-version candidates into private drafts."""
    if status is RunStatus.SUCCEEDED:
        await skill2env.complete_generation(
            session, services.storage, job, GenerationResult.model_validate(result)
        )


async def reconcile_credential(
    session: AsyncSession, services: Services, job: JobSubmission, runner: JobRunner
) -> None:
    """Publish valid rotation and retry safe channel release independently."""
    rotation = getattr(runner, "read_auth_rotation", None)
    if rotation is None:
        return
    updated = await rotation(job.job_id)
    if updated is not None:
        try:
            await skill2env.reconcile_generation_credential(
                session, services.secrets, job, *updated
            )
            await session.commit()
        except (
            skill2env.Skill2EnvRefused,
            CredentialTooShort,
            CredentialShapeRejected,
        ) as exc:
            logger.warning(
                "conversion %s rejected login rotation: %s",
                job.job_id,
                type(exc).__name__,
            )
    release = getattr(runner, "release_auth_rotation", None)
    if release is not None:
        await release(job.job_id)


LIFECYCLE = JobPluginLifecycle(
    plugin=PLUGIN,
    prepare=prepare,
    checkpoint=checkpoint,
    complete=complete,
    reconcile_credential=reconcile_credential,
)
