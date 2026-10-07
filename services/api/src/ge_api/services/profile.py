"""An account's own profile, and the names any member may read by account id."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Identity, User
from ge_api.profile_schemas import PersonNameRead, ProfileWrite
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings


async def read_profile(session: AsyncSession, user_id: str) -> User | None:
    """The account's row as stored now, or None when it has none."""
    row: User | None = await session.scalar(
        sa.select(User)
        .where(User.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return row


async def save_profile(
    session: AsyncSession, user_id: str, profile: ProfileWrite
) -> User | None:
    """Replace the profile and set `display_name` to its first and last name."""
    # Security check, 2026-10-07: a typed name is not verified and two accounts may
    # hold the same one. No uniqueness rule: people share names; the role label is
    # server-set, and People shows the admin each account's WorkOS email.
    name = " ".join(filter(None, (profile.first_name, profile.last_name))) or None
    # Security check, 2026-10-07: the leaderboard route also answers a caller with no
    # user, but production's only way in is the web, whose bridge answers 401 without
    # a session (ADR-0010). Re-opening visitor reads would make saved names public.
    await session.execute(
        sa.update(User)
        .where(User.user_id == user_id)
        .values(**profile.model_dump(), display_name=name)
    )
    return await read_profile(session, user_id)


async def workos_subject(
    session: AsyncSession, identity: IdentitySettings, user_id: str
) -> str | None:
    """The account's subject under the configured WorkOS application, if any."""
    if not identity.workos_client_id:
        return None
    subject: str | None = await session.scalar(
        sa.select(Identity.subject)
        .where(
            Identity.user_id == user_id,
            Identity.provider == workos_provider(identity),
        )
        .order_by(Identity.subject)
        .limit(1)
    )
    return subject


async def store_email(session: AsyncSession, user_id: str, email: str) -> None:
    """Fill the account's email once; a stored email is never overwritten."""
    await session.execute(
        sa.update(User)
        .where(User.user_id == user_id, User.email.is_(None))
        .values(email=email)
    )


async def person_names(
    session: AsyncSession, user_ids: list[str]
) -> list[PersonNameRead]:
    """Name and role for each id that is an account, inactive ones included."""
    if not user_ids:
        return []
    rows = await session.execute(
        sa.select(User.user_id, User.display_name, User.role)
        .where(User.user_id.in_(user_ids))
        .order_by(User.user_id)
    )
    return [
        PersonNameRead(user_id=user_id, name=name, role=role)
        for user_id, name, role in rows
    ]
