"""Application policy for new forks, distinct from launches and paid downloads."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class ForkAdmission(Protocol):
    """Return the checked organization or raise SpendRefused; calls are idempotent."""

    async def __call__(self, session: AsyncSession, *, user_id: str) -> UUID | None:
        """Decide in the caller's transaction; refusal is amount-free."""
        ...


_policy = ContextVar[ForkAdmission | None]("fork_admission", default=None)


@contextmanager
def fork_admission_scope(policy: ForkAdmission | None) -> Iterator[None]:
    """Bind the deployment's fork policy to this task and its children."""
    token = _policy.set(policy)
    try:
        yield
    finally:
        _policy.reset(token)


def fork_admission_bound() -> bool:
    """Whether this task has a fork policy bound."""
    return _policy.get() is not None


async def admit_fork(session: AsyncSession, *, user_id: str) -> UUID | None:
    """Return the checked organization for this fork, or propagate the refusal."""
    policy = _policy.get()
    if policy is None:
        return None
    return await policy(session, user_id=user_id)
