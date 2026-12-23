"""Owner-managed, exact-email grants to existing GE accounts."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import User
from ge_api.services.identity import can_sign_in


class ShareAccountInvalid(ValueError):
    """An email does not name one active account the caller may share with."""


async def resolve_share_account(
    session: AsyncSession,
    email: str,
    *,
    owner_id: str,
    owner_label: str,
) -> User:
    """Resolve one active non-owner account by its exact trimmed sign-in email."""
    users = list(
        await session.scalars(
            sa.select(User)
            .where(
                sa.func.lower(User.email) == email.strip().lower(),
                can_sign_in(),
            )
            .limit(2)
        )
    )
    if len(users) != 1:
        raise ShareAccountInvalid(
            "Use the exact email of one active GE account. The recipient must sign in "
            "first; duplicate emails need an administrator to resolve them."
        )
    if users[0].user_id == owner_id:
        raise ShareAccountInvalid(f"The {owner_label} owner already has access.")
    return users[0]
