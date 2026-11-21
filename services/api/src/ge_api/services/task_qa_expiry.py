"""Marks live Task QA conversations whose sign-in expiry their next wake must read."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.credentials import refreshable_sign_in


async def mark_expiring_sessions(
    db: AsyncSession,
    *,
    deployment: str | None = None,
    credential_id: UUID | None = None,
) -> list[UUID]:
    """Set a fresh `look_at` on live conversations whose sign-in expiry arms a deadline,
    so the next wake reads that expiry; returns them."""
    live = TaskQaSession.status.in_(("starting", "running"))
    expiring = (
        sa.select(TaskQaSession.session_id)
        .join(
            UserCredential, UserCredential.credential_id == TaskQaSession.credential_id
        )
        .where(
            live,
            UserCredential.expires_at.is_not(None),
            sa.not_(refreshable_sign_in()),
        )
    )
    if deployment is not None:
        expiring = expiring.where(TaskQaSession.deployment == deployment)
    if credential_id is not None:
        expiring = expiring.where(TaskQaSession.credential_id == credential_id)
    session_ids = list(await db.scalars(expiring))
    if session_ids:
        # A pending look is replaced too: its wake may have read no expiry before this
        # commit, and the dispatcher clears a look only while it is the one delivered.
        await db.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id.in_(session_ids), live)
            .values(look_at=sa.func.clock_timestamp())
        )
    return session_ids
