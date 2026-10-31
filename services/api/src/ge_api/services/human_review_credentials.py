"""Source-job credential contexts shared by preparation and cached review delivery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload, selectinload

from ge_api.db.tables import (
    JobCredential,
    JobGatewayRoute,
    JobLogRedactionContext,
    JobSubmission,
)
from ge_api.services import job_logs
from ge_api.services.display_scrub import scrub_generation
from ge_api.services.human_review_contract import ReviewArtifactError
from ge_api.services.job_log_redaction import MAX_CONTEXTS, _revoked_context
from ge_api.services.visibility import job_evidence_allowed, readable_trial
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import Scrubber


@dataclass(frozen=True)
class ReviewScrubContext:
    """Keep reusable private material and its server-private persisted certificate."""

    job_id: UUID
    owner_id: str | None
    generation: int
    fingerprint: str
    scrubber: Scrubber
    revision: tuple[Any, ...] = ()
    contributors: tuple[ReviewScrubContext, ...] = ()
    lineage: tuple[Any, ...] = ()
    principal: Principal | None = None

    def matches_trial(self, trial_id: UUID, job_id: UUID) -> bool:
        """Match the exact requested trial and current job certified by this context."""
        return (
            self.job_id == job_id and bool(self.lineage) and self.lineage[0] == trial_id
        )

    def binding(self) -> dict[str, Any]:
        """Return server-private ownership, lineage and credential digests."""
        if self.contributors:
            return {
                "lineage": [
                    str(value) if isinstance(value, UUID) else value
                    for value in self.lineage
                ],
                "contributors": [
                    {"job_id": str(context.job_id), **context.binding()}
                    for context in self.contributors
                ],
            }
        return {
            "owner_id": self.owner_id,
            "fingerprint": self.fingerprint,
        }


async def _context_revision(session: AsyncSession, job_id: UUID) -> tuple[Any, ...]:
    """Snapshot bounded source metadata so material reads cannot hide invalidation."""
    contexts = (
        await session.execute(
            sa.select(
                JobLogRedactionContext.context_id,
                JobLogRedactionContext.secret_ref,
                JobLogRedactionContext.invalidated_at,
                JobLogRedactionContext.purged_at,
                _revoked_context(),
            )
            .where(JobLogRedactionContext.job_id == job_id)
            .order_by(JobLogRedactionContext.context_id)
            .limit(MAX_CONTEXTS + 1)
        )
    ).all()
    bindings = (
        await session.execute(
            sa.select(JobCredential.role, JobCredential.credential_id)
            .where(JobCredential.job_id == job_id)
            .order_by(JobCredential.role)
        )
    ).all()
    gateway = await session.scalar(
        sa.select(JobGatewayRoute.secret_ref).where(JobGatewayRoute.job_id == job_id)
    )
    policy = await session.scalar(
        sa.select(JobSubmission.log_redaction_by_pattern).where(
            JobSubmission.job_id == job_id
        )
    )
    return tuple(map(tuple, contexts)), tuple(map(tuple, bindings)), gateway, policy


async def _contributing_jobs(
    session: AsyncSession, principal: Principal, trial_id: UUID, job_id: UUID
) -> tuple[list[JobSubmission], tuple[Any, ...]]:
    """Authorize current and canonical root evidence before resolving either vault."""
    from ge_api.services.jobs import regrade_root_trial

    try:
        trial = await readable_trial(
            session, principal, trial_id, populate_existing=True
        )
        if trial is None or trial.job_id != job_id:
            raise ValueError("source association unavailable")
        current = await session.get(
            JobSubmission, job_id, options=[raiseload("*")], populate_existing=True
        )
        if current is None:
            raise ValueError("source job unavailable")
        root_trial = await regrade_root_trial(session, trial)
        root = await readable_trial(
            session, principal, root_trial.trial_id, populate_existing=True
        )
        if root is None or root.job_id is None:
            raise ValueError("root evidence unavailable")
        root_job = await session.get(
            JobSubmission, root.job_id, options=[raiseload("*")], populate_existing=True
        )
        if root_job is None:
            raise ValueError("root source unavailable")
        canonical = root_job.source_agent_job_id or root.job_id
        source_id = current.source_agent_job_id or canonical
        if current.retry_of_trial_id is not None and (
            source_id == current.job_id
            or (
                root.trial_id == trial.trial_id
                and current.retry_of_trial_id != trial.trial_id
            )
        ):
            raise ValueError("root lineage unavailable")
        if root.trial_id != trial.trial_id and source_id != canonical:
            raise ValueError("root source does not match")
        ids = {job_id, source_id}
        jobs = list(
            await session.scalars(
                sa.select(JobSubmission)
                .options(
                    raiseload("*"),
                    selectinload(JobSubmission.credentials),
                    selectinload(JobSubmission.gateway_route),
                )
                .where(
                    JobSubmission.job_id.in_(ids),
                    JobSubmission.purged_at.is_(None),
                    job_evidence_allowed(principal),
                )
                .order_by(JobSubmission.job_id)
                .execution_options(populate_existing=True)
            )
        )
        by_job = {job.job_id: job for job in jobs}
        if set(by_job) != ids or (
            source_id != job_id and by_job[source_id].submitted_by != root.submitted_by
        ):
            raise ValueError("source ownership unavailable")
        lineage = (
            trial.trial_id,
            trial.job_id,
            current.retry_of_trial_id,
            current.source_agent_job_id,
            current.source_evidence_digest,
            root.trial_id,
            root.job_id,
            root.submitted_by,
            source_id,
        )
        return jobs, lineage
    except Exception:
        raise ReviewArtifactError(
            "unavailable_credentials", "Review credential context is unavailable"
        ) from None


async def release_review_session(session: AsyncSession) -> None:
    """Close a read phase after refusing pending ORM mutations."""
    if session.new or session.dirty or session.deleted:
        raise ReviewArtifactError(
            "changed_credentials",
            "Review credential reads require committed source metadata",
        )
    await session.close()


@asynccontextmanager
async def review_scrub_reservation(
    session: AsyncSession, principal: Principal
) -> AsyncIterator[None]:
    """Charge vault reads once to their retained actor/session/task review owner."""
    from ge_api.services.human_review_admission import owns_review_reservation
    from ge_api.services.human_review_read_admission import read_reservation

    if owns_review_reservation(session, principal.user_id):
        yield
        return
    await release_review_session(session)
    async with read_reservation(session, principal.user_id) as admitted:
        if not admitted:
            raise ReviewArtifactError(
                "resource_limit", "Review credential read capacity is occupied; retry"
            )
        yield


class _ReviewSecretReader:
    """Apply credential policy while releasing sessions for vault I/O."""

    def __init__(self, session: AsyncSession, store: SecretStore) -> None:
        """Retain only the existing session and caller-provided secret port."""
        self.session = session
        self.store = store

    async def get(self, ref: str) -> str:
        """Drain one admitted vault lookup with no request transaction or locks."""
        from ge_api.services.async_owned_work import complete_owned_work

        await release_review_session(self.session)
        return await complete_owned_work(asyncio.create_task(self.store.get(ref)))

    async def put(self, secret: str) -> str:
        """Refuse mutations through the review-only credential reader."""
        raise ReviewArtifactError(
            "unavailable_credentials", "Review credential access is read-only"
        )

    async def delete(self, ref: str) -> None:
        """Refuse mutations through the review-only credential reader."""
        raise ReviewArtifactError(
            "unavailable_credentials", "Review credential access is read-only"
        )


async def load_review_scrub_context(
    session: AsyncSession,
    secrets: SecretStore | None,
    job_id: UUID,
    *,
    trial_id: UUID,
    principal: Principal,
) -> ReviewScrubContext:
    """Require the exact source association and canonical credential context."""
    async with review_scrub_reservation(session, principal):
        try:
            jobs, lineage = await _contributing_jobs(
                session, principal, trial_id, job_id
            )
            if secrets is None:
                raise ValueError("source context unavailable")
            contributors = []
            for job in jobs:
                generation = await scrub_generation(session, job)
                revision = await _context_revision(session, job.job_id)
                scrubber, fingerprint = await job_logs.credential_scrubber(
                    session, _ReviewSecretReader(session, secrets), job
                )
                contributors.append(
                    ReviewScrubContext(
                        job.job_id,
                        job.submitted_by,
                        generation,
                        fingerprint,
                        scrubber,
                        revision,
                    )
                )
            current = next(
                context for context in contributors if context.job_id == job_id
            )
            if len(contributors) == 1:
                context = ReviewScrubContext(
                    job_id,
                    current.owner_id,
                    current.generation,
                    current.fingerprint,
                    current.scrubber,
                    current.revision,
                    lineage=lineage,
                    principal=principal,
                )
            else:
                bindings = [
                    {"job_id": str(item.job_id), **item.binding()}
                    for item in contributors
                ]
                context = ReviewScrubContext(
                    job_id,
                    current.owner_id,
                    current.generation,
                    digest_bytes(json.dumps(bindings, sort_keys=True).encode()),
                    Scrubber.combine(item.scrubber for item in contributors),
                    current.revision,
                    tuple(contributors),
                    lineage,
                    principal,
                )
            await validate_review_scrub_revision(session, context, trial_id)
            return context
        except Exception:
            raise ReviewArtifactError(
                "unavailable_credentials", "Review credential context is unavailable"
            ) from None


async def validate_review_scrub_revision(
    session: AsyncSession,
    context: ReviewScrubContext,
    trial_id: UUID,
    *,
    lock: bool = False,
) -> None:
    """Recheck source metadata after loading, without another vault or artifact read."""
    if context.principal is None:
        raise ReviewArtifactError(
            "unavailable_credentials", "Review credential context is unavailable"
        )
    jobs, lineage = await _contributing_jobs(
        session, context.principal, trial_id, context.job_id
    )
    expected = context.contributors or (context,)
    by_job = {job.job_id: job for job in jobs}
    changed = lineage != context.lineage or set(by_job) != {
        item.job_id for item in expected
    }
    for item in expected:
        job = by_job.get(item.job_id)
        changed = changed or (
            job is None
            or job.submitted_by != item.owner_id
            or await scrub_generation(session, job, lock=lock) != item.generation
            or await _context_revision(session, item.job_id) != item.revision
        )
    if changed:
        raise ReviewArtifactError(
            "changed_credentials",
            "Review credential context changed; retry the request",
        )


async def authorized_review_scrub_context(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    secrets: SecretStore | None,
    *,
    expected_job_id: UUID | None = None,
) -> ReviewScrubContext | None:
    """Authorize exact trial evidence before reading the submitting job's material."""
    trial = await readable_trial(session, principal, trial_id)
    if trial is None:
        return None
    if trial.job_id is None or (
        expected_job_id is not None and trial.job_id != expected_job_id
    ):
        raise ReviewArtifactError(
            "unavailable_credentials", "Review credential context is unavailable"
        )
    return await load_review_scrub_context(
        session, secrets, trial.job_id, trial_id=trial_id, principal=principal
    )


async def validate_review_scrub_context(
    session: AsyncSession,
    secrets: SecretStore | None,
    job_id: UUID,
    trial_id: UUID,
    binding: dict[str, Any] | None,
    *,
    principal: Principal,
) -> ReviewScrubContext:
    """Recertify frozen ownership and material after credential epoch changes."""
    context = await load_review_scrub_context(
        session, secrets, job_id, trial_id=trial_id, principal=principal
    )
    if binding != context.binding():
        raise ReviewArtifactError(
            "changed_credentials",
            "Review credential context changed; cached evidence is withheld",
        )
    return context
