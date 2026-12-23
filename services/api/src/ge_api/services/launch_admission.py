"""Application policy for new work, including launches from background tasks."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession


class LaunchAdmission(Protocol):
    """Return the named or resolved payer, or raise SpendRefused. It only decides: one
    launch may ask it more than once, so it must not count or reserve."""

    async def __call__(
        self,
        session: AsyncSession,
        *,
        user_id: str | None,
        organization_id: UUID | None,
    ) -> UUID | None:
        """Use the caller's transaction. A refusal must disclose no amounts."""
        ...


_policy = ContextVar[LaunchAdmission | None]("launch_admission", default=None)


@contextmanager
def admission_scope(policy: LaunchAdmission | None) -> Iterator[None]:
    """Bind the deployment's callable to this task and its children."""
    token = _policy.set(policy)
    try:
        yield
    finally:
        _policy.reset(token)


async def _launch_payer(
    session: AsyncSession, *, user_id: str | None, organization_id: UUID | None
) -> UUID | None:
    """Allow every launch, under the organization named or else the user's launch
    organization, read here so the caller stores it on the row and on each transfer."""
    if organization_id is not None or user_id is None:
        return organization_id
    # `launch_organization` selects from `organizations` in every branch, so what it
    # returns exists and needs no second lookup.
    return await session.scalar(
        sa.select(sa.func.launch_organization(user_id, type_=sa.Uuid))
    )


async def admit_launch(
    session: AsyncSession, *, user_id: str | None, organization_id: UUID | None = None
) -> UUID | None:
    """Return the organization to store for this launch, or propagate the refusal."""
    policy = _policy.get() or _launch_payer
    return await policy(session, user_id=user_id, organization_id=organization_id)
