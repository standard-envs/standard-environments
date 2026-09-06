"""Transactional external-identity mapping to GE-owned principals."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    User,
    UserCapability,
)
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role


class DatabasePrincipalRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def resolve(self, provider: str, subject: str) -> Principal | None:
        async with self._sessions() as session, session.begin():
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return None
            identity = await session.get(Identity, (provider, subject))
            if identity is None:
                await session.execute(
                    sa.text(
                        "SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"
                    ),
                    {"identity": f"{provider}\n{subject}"},
                )
                if await session.get(IdentityDeletion, (provider, subject)) is not None:
                    return None
                identity = await session.get(Identity, (provider, subject))
            if identity is None:
                user = User(user_id=str(uuid4()), role=Role.CONTRIBUTOR, is_active=True)
                session.add(user)
                await session.flush()
                identity = Identity(
                    provider=provider, subject=subject, user_id=user.user_id
                )
                session.add_all(
                    [
                        identity,
                        Contributor(
                            user_id=user.user_id,
                            handle=user.user_id,
                            status=ContributorStatus.QUALIFYING,
                        ),
                    ]
                )
                await session.flush()
            return await self._principal(session, identity.user_id)

    async def principal_for(self, user_id: str) -> Principal | None:
        async with self._sessions() as session:
            return await self._principal(session, user_id)

    @staticmethod
    async def _principal(session: AsyncSession, user_id: str) -> Principal | None:
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            return None
        deleted = await session.scalar(
            sa.select(
                sa.exists().where(
                    Identity.user_id == user_id,
                    Identity.provider == IdentityDeletion.provider,
                    Identity.subject == IdentityDeletion.subject,
                )
            )
        )
        if deleted:
            return None
        capabilities = await session.scalars(
            sa.select(UserCapability.capability).where(
                UserCapability.user_id == user_id
            )
        )
        return Principal(
            user_id=user.user_id,
            role=user.role,
            capabilities=frozenset(capabilities),
            display_name=user.display_name,
        )
