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
from ge_api.services.identity_lifecycle import identity_lock
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role


class DatabasePrincipalRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def resolve(
        self, provider: str, subject: str, *, email: str | None = None
    ) -> Principal | None:
        """Map the identity to its account, creating one on first sign-in."""
        async with self._sessions() as session, session.begin():
            if await session.get(IdentityDeletion, (provider, subject)) is not None:
                return None
            identity = await session.get(Identity, (provider, subject))
            if identity is None:
                await identity_lock(session, f"{provider}\n{subject}")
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
            user_id = identity.user_id
            if email is not None:
                # WorkOS signs the token's email: it is the account's email of record.
                await session.execute(
                    sa.update(User)
                    .where(User.user_id == user_id, User.email.is_distinct_from(email))
                    .values(email=email)
                )
        return await self.principal_for(user_id)

    async def principal_for(self, user_id: str) -> Principal | None:
        async with self._sessions() as session, session.begin():
            return await self.locked_principal(session, user_id)

    @staticmethod
    async def locked_principal(session: AsyncSession, user_id: str) -> Principal | None:
        """`_principal` under the users key-share lock and each identity's shared
        advisory lock, so a concurrent reconcile() tombstone serialises with it."""
        await session.execute(
            sa.select(User.user_id)
            .where(User.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )
        identities = await session.scalars(
            sa.select(Identity)
            .where(Identity.user_id == user_id)
            .order_by(Identity.provider, Identity.subject)
        )
        for identity in identities:
            await identity_lock(
                session, f"{identity.provider}\n{identity.subject}", shared=True
            )
        return await DatabasePrincipalRepository._principal(session, user_id)

    @staticmethod
    async def read_principal(session: AsyncSession, user_id: str) -> Principal | None:
        """`_principal` without its locks, for a check in a transaction that goes on to
        call out and must not hold off a concurrent tombstone meanwhile."""
        return await DatabasePrincipalRepository._principal(session, user_id)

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
